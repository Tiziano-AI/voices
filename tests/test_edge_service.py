"""Saving a reviewed take as a voice happens once, whatever races it, survives a crash, and a failed save can be
retried; a save refused because its voice changed stays refused."""

import itertools
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from fakes.crashing_disk import disk_state
from fastapi.testclient import TestClient
from helpers import MOCK_AUDIO, make_clone_draft, make_design_draft, save_voice
from httpx import Response
from studio_app import decoder, finished, review, studio_client

from voices.edge import service
from voices.edge.contracts import CloneSaveRequest
from voices.jobs.takes import REFUSED_TAKE
from voices.store import durable, publication
from voices.workflow import clone_voice

SAVE = {"voice_id": "stage_voice", "name": "Stage Voice", "transcript": "Approved.", "overwrite": False}


class Killed(BaseException):
    """The Studio process died here; no handler of the save sees it."""


def _saved_voices(library: Path) -> list[str]:
    return sorted(entry.name for entry in library.iterdir() if not entry.name.startswith("."))


def _created_at(library: Path, voice_id: str) -> str:
    return json.loads((library / voice_id / "voice.json").read_bytes())["created_at"]


def test_concurrent_saves_of_one_take_publish_one_voice(tmp_path):
    client = studio_client(tmp_path)
    entered, release = threading.Event(), threading.Event()
    real_prepare = clone_voice.prepare_clone_voice
    calls = 0

    def held_prepare(**arguments):
        nonlocal calls
        calls += 1
        entered.set()
        release.wait(5)
        return real_prepare(**arguments)

    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()),
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=MOCK_AUDIO),
        patch.object(service, "prepare_clone_voice", side_effect=held_prepare),
        client,
    ):
        view = finished(client, review(client))
        body = {"review_job_id": view["id"], **SAVE}
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(client.post, "/api/clone/save", json=body)
            assert entered.wait(5)
            second = pool.submit(client.post, "/api/clone/save", json=body)
            release.set()
            responses = [first.result(), second.result()]

    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    assert calls == 1
    assert _saved_voices(tmp_path / "voices") == ["stage_voice"]


def test_a_failed_save_leaves_the_take_to_save_again(tmp_path):
    client = studio_client(tmp_path, raise_server_exceptions=False)
    real_publish = publication.publish_voice
    attempts = 0

    def flaky_publish(*arguments, **options):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("disk went away")
        return real_publish(*arguments, **options)

    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()),
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=MOCK_AUDIO),
        patch.object(publication, "publish_voice", side_effect=flaky_publish),
        client,
    ):
        view = finished(client, review(client))
        body = {"review_job_id": view["id"], **SAVE}
        failed = client.post("/api/clone/save", json=body)
        saved = client.post("/api/clone/save", json=body)

    assert failed.status_code == 500
    assert saved.status_code == 200
    assert saved.json()["record"]["id"] == "stage_voice"
    assert _saved_voices(tmp_path / "voices") == ["stage_voice"]


def _crashed_save(tmp_path: Path, *, published: bool, **save: object) -> str:
    """Review a take, then kill the Studio inside its save, just after (or before) the voice was published.

    Each voice record made gets a later ``created_at``, as a save a second later would. Returns the review job's id.
    """
    real_publish = publication.publish_voice

    def killed(*arguments, **options):
        if published:
            real_publish(*arguments, **options)
        raise Killed

    client = studio_client(tmp_path)
    with client:
        view = finished(client, review(client))
        context = client.app.state.context
        request = CloneSaveRequest(review_job_id=view["id"], **{**SAVE, **save})
        with patch.object(publication, "publish_voice", side_effect=killed), pytest.raises(Killed):
            service.save_reviewed_take(context, request)
    return view["id"]


@pytest.fixture
def ticking_clock():
    """Stamp each new voice record one second after the last, so a record made again is told apart."""
    seconds = itertools.count()
    stamps = (f"2026-12-10T12:00:{next(seconds):02d}Z" for _ in itertools.count())
    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()),
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=MOCK_AUDIO),
        patch.object(clone_voice, "utc_now", side_effect=lambda: next(stamps)),
    ):
        yield


@pytest.mark.parametrize("overwrite", [False, True])
def test_a_save_the_studio_died_after_publishing_ends_as_that_one_save_when_repeated(
    tmp_path, ticking_clock, overwrite
):
    job_id = _crashed_save(tmp_path, published=True, overwrite=overwrite)
    library = tmp_path / "voices"
    first = _created_at(library, "stage_voice")

    with studio_client(tmp_path) as restarted:
        repeated = restarted.post("/api/clone/save", json={"review_job_id": job_id, **SAVE, "overwrite": overwrite})
        view = restarted.get(f"/api/jobs/{job_id}").json()

    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["record"]["created_at"] == first == "2026-12-10T12:00:00Z"
    assert _saved_voices(library) == ["stage_voice"]
    assert view["stages"][0]["voice_id"] == "stage_voice"
    assert not (library / ".publications" / f"{job_id}.0.save.json").exists(), "Its receipt went once recorded."


def test_after_such_a_crash_a_different_save_is_refused_and_the_take_shows_the_voice_it_became(tmp_path, ticking_clock):
    job_id = _crashed_save(tmp_path, published=True)

    with studio_client(tmp_path) as restarted:
        renamed = restarted.post("/api/clone/save", json={"review_job_id": job_id, **SAVE, "voice_id": "other"})
        view = restarted.get(f"/api/jobs/{job_id}").json()

    assert renamed.status_code == 409
    assert renamed.json()["detail"] == service.SAVED_DIFFERENTLY
    assert view["stages"][0]["voice_id"] == "stage_voice"
    assert _saved_voices(tmp_path / "voices") == ["stage_voice"]


def test_a_save_the_studio_died_before_publishing_leaves_the_take_free_for_another_id(tmp_path, ticking_clock):
    job_id = _crashed_save(tmp_path, published=False)

    with studio_client(tmp_path) as restarted:
        renamed = restarted.post("/api/clone/save", json={"review_job_id": job_id, **SAVE, "voice_id": "other"})

    assert renamed.status_code == 200, renamed.text
    assert _saved_voices(tmp_path / "voices") == ["other"]


def test_a_take_still_under_review_cannot_be_saved(tmp_path):
    release = threading.Event()
    client = studio_client(tmp_path)
    engine = client.app.state.context.runner.context.engine
    engine.handlers["recognize"] = lambda **arguments: (release.wait(5), engine._transcript(**arguments))[1]

    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()),
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=MOCK_AUDIO),
        client,
    ):
        view = review(client)
        early = client.post("/api/clone/save", json={"review_job_id": view["id"], **SAVE})
        release.set()
        finished(client, view)

    assert early.status_code == 400
    assert early.json()["detail"] == "This take's review has not finished, so it cannot be saved yet."
    assert not (tmp_path / "voices" / "stage_voice").exists()


def test_a_repeated_save_answers_with_the_voice_it_saved_even_once_another_holds_its_id(tmp_path, ticking_clock):
    """Before, a repeat read the library again, so a voice saved over it since came back as this take's."""
    with studio_client(tmp_path) as client:
        view = finished(client, review(client))
        body = {"review_job_id": view["id"], **SAVE}
        saved = client.post("/api/clone/save", json=body)
        save_voice(tmp_path / "voices", make_clone_draft("stage_voice", name="Someone Else"), overwrite=True)
        repeated = client.post("/api/clone/save", json=body)

    assert saved.status_code == repeated.status_code == 200
    assert repeated.json() == saved.json()
    assert repeated.json()["record"]["name"] == "Stage Voice"
    assert _created_at(tmp_path / "voices", "stage_voice") == "2026-04-08T12:00:00Z"  # The other voice stays.


def _cut_after_commit(context: service.StudioContext, request: CloneSaveRequest) -> None:
    """Kill a save that replaces a voice just after it committed, as it moves the voice it replaces aside."""
    real_rename = durable.rename

    def rename(dir_fd: int, source: str, target: str) -> None:
        if target.endswith(".retired"):
            raise Killed
        real_rename(dir_fd, source, target)

    with patch.object(durable, "rename", side_effect=rename), pytest.raises(Killed):
        service.save_reviewed_take(context, request)


def _newer_voice_saved(tmp_path: Path) -> dict[str, bytes]:
    """Move the voice the save was told to replace away and put a newer one at its id, as a writer outside the
    journal (an older Voices, Finder, a sync tool) would; return the newer voice's files."""
    library = tmp_path / "voices"
    (library / "stage_voice").rename(tmp_path / "moved-away")
    save_voice(tmp_path / "elsewhere", make_clone_draft("stage_voice", name="Someone Newer"))
    (tmp_path / "elsewhere" / "stage_voice").rename(library / "stage_voice")
    return disk_state(library / "stage_voice")


def _saved_again(client: TestClient, body: dict[str, object]) -> list[Response]:
    """The same save twice, then a save of the take under another id."""
    other = {**body, "voice_id": "other", "overwrite": False}
    return [client.post("/api/clone/save", json=payload) for payload in (body, body, other)]


@pytest.mark.parametrize("recovered_by", ["a studio start", "an unrelated save"])
def test_a_save_refused_as_its_voice_changed_stays_refused_and_never_replaces_the_newer_voice(
    tmp_path, ticking_clock, recovered_by
):
    library = tmp_path / "voices"
    save_voice(library, make_clone_draft("stage_voice", name="Replaced"))
    with studio_client(tmp_path) as client:
        view = finished(client, review(client))
        body = {"review_job_id": view["id"], **SAVE, "overwrite": True}
        _cut_after_commit(client.app.state.context, CloneSaveRequest.model_validate(body))
        newer = _newer_voice_saved(tmp_path)
        if recovered_by == "an unrelated save":
            save_voice(library, make_design_draft("unrelated_voice"))
            answers = _saved_again(client, body)
    if recovered_by == "a studio start":
        with studio_client(tmp_path) as restarted:
            answers = _saved_again(restarted, body)

    same, again, other = answers
    assert [answer.status_code for answer in answers] == [409, 409, 409]
    assert same.json() == again.json()
    assert same.json()["error_code"] == "PublicationConflictError"
    assert "Voice 'stage_voice' changed while it was being saved, so nothing was saved" in same.json()["detail"]
    assert other.json()["detail"] == REFUSED_TAKE.format(voice_id="stage_voice")
    assert disk_state(library / "stage_voice") == newer
    unrelated = ["unrelated_voice"] if recovered_by == "an unrelated save" else []
    assert _saved_voices(library) == ["stage_voice", *unrelated]
    receipt = json.loads((library / ".publications" / f"{view['id']}.0.save.json").read_bytes())
    assert receipt["state"] == "refused", "kept with the take until its job goes"
