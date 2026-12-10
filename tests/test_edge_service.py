"""Saving a reviewed take as a voice happens once, whatever races it, and a failed save can be retried."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from helpers import MOCK_AUDIO
from studio_app import decoder, finished, review, studio_client

from voices.edge import service
from voices.workflow import clone_voice

SAVE = {"voice_id": "stage_voice", "name": "Stage Voice", "transcript": "Approved.", "overwrite": False}


def _saved_voices(library: Path) -> list[str]:
    return sorted(entry.name for entry in library.iterdir() if not entry.name.startswith("."))


def test_concurrent_saves_of_one_take_publish_one_voice(tmp_path):
    client = studio_client(tmp_path)
    entered, release = threading.Event(), threading.Event()
    real_clone = clone_voice.clone_reference_voice
    calls = 0

    def held_clone(**arguments):
        nonlocal calls
        calls += 1
        entered.set()
        release.wait(5)
        return real_clone(**arguments)

    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()),
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=MOCK_AUDIO),
        patch.object(service, "clone_reference_voice", side_effect=held_clone),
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
    real_clone = clone_voice.clone_reference_voice
    attempts = 0

    def flaky_clone(**arguments):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("disk went away")
        return real_clone(**arguments)

    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()),
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=MOCK_AUDIO),
        patch.object(service, "clone_reference_voice", side_effect=flaky_clone),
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
