"""A compare is one preview job: each voice's take stands alone, through generation, reference and job-file failures."""

import errno
from functools import partial
from pathlib import Path

import pytest
from fakes.engine import FakeEngine
from fastapi.testclient import TestClient
from helpers import seed_voice
from studio_app import BASE_URL, run, studio_app

from voices.domain.errors import GenerationError
from voices.jobs.runner import JobRunner
from voices.jobs.store import JobStore
from voices.store import library_store

VOICES = ["alpha_voice", "beta_voice", "gamma_voice"]


def _library(tmp_path: Path) -> Path:
    library = tmp_path / "voices"
    for voice_id in VOICES:
        seed_voice(library, voice_id)
    return library


def _export(client: TestClient, clip: dict) -> dict:
    response = client.post(f"/api/jobs/{clip['job_id']}/stages/{clip['stage']}/export")
    assert response.status_code == 200, response.text
    return response.json()


def test_compare_keeps_successful_audio_and_export_when_another_voice_fails(tmp_path: Path):
    _library(tmp_path)

    def speak(**_arguments):
        # Calls are recorded before they run: the second voice's generation fails.
        if len(engine.calls) == 2:
            raise GenerationError("Synthetic generation failure.")
        return engine.audio()

    engine = FakeEngine(speak=speak)
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        view = run(client, "preview", {"voice_ids": VOICES, "text": "Keep every success."})
        alpha, beta, gamma = view["stages"]
        assert view["state"] == "failed"
        assert beta["clip"] is None
        assert beta["error"] == {"code": "generation", "message": "Synthetic generation failure."}
        for stage, voice_id in ((alpha, "alpha_voice"), (gamma, "gamma_voice")):
            assert stage["error"] is None
            audio = client.get(stage["clip"]["audio_url"])
            export = _export(client, stage["clip"])
            assert client.get(export["audio_url"]).content == audio.content
            assert export["record"]["voice_id"] == voice_id
    assert len(engine.calls) == 3


def test_a_compare_take_the_disk_refuses_pauses_the_queue_and_is_kept_without_speaking_again(tmp_path, monkeypatch):
    monkeypatch.setattr("voices.edge.app.JobRunner", partial(JobRunner, retry=0.02))
    _library(tmp_path)
    engine = FakeEngine()
    write_blob = JobStore.write_blob
    refused: list[str] = []

    def write_take(store, job_id, name, data):
        if name == "stage-1.wav" and not refused:
            refused.append(name)
            raise OSError(errno.ENOSPC, "No space left on device")
        return write_blob(store, job_id, name, data)

    monkeypatch.setattr(JobStore, "write_blob", write_take)
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        view = run(client, "preview", {"voice_ids": VOICES, "text": "Keep the successful audio."})
        assert [stage["state"] for stage in view["stages"]] == ["done", "done", "done"]
        for stage in view["stages"]:
            assert client.get(stage["clip"]["audio_url"]).status_code == 200
    assert refused == ["stage-1.wav"]
    assert len(engine.calls) == 3, "The refused take was stored once the disk had room, not spoken again."


@pytest.mark.parametrize("failure", ["reference-directory", "reference-read"])
def test_compare_keeps_successful_takes_through_voice_io_failure(tmp_path, monkeypatch, failure):
    library = _library(tmp_path)
    engine = FakeEngine()
    open_directory = library_store.os.open
    open_asset = library_store._open_voice_asset

    def open_reference_directory(path, flags, *args, **kwargs):
        if path == library / "beta_voice":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return open_directory(path, flags, *args, **kwargs)

    class Unreadable:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.handle.close()

        def read(self):
            raise OSError(errno.EIO, "Input/output error")

    def open_reference_asset(directory_fd, name, voice_id):
        handle = open_asset(directory_fd, name, voice_id)
        return Unreadable(handle) if voice_id == "beta_voice" else handle

    patches = {
        "reference-directory": (library_store.os, "open", open_reference_directory),
        "reference-read": (library_store, "_open_voice_asset", open_reference_asset),
    }
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        with monkeypatch.context() as patch:
            patch.setattr(*patches[failure])
            view = run(client, "preview", {"voice_ids": VOICES, "text": "Keep the successful audio."})
        alpha, beta, gamma = view["stages"]
        assert beta["clip"] is None and beta["error"]["code"] == "invalid_voice_entry"
        expected_cause = {"reference-directory": "Permission denied", "reference-read": "Input/output error"}[failure]
        assert expected_cause in beta["error"]["message"]
        assert "beta_voice" in beta["error"]["message"] and "Check" in beta["error"]["message"]
        assert str(library) not in beta["error"]["message"]
        assert len(engine.calls) == 2
        for stage in (alpha, gamma):
            audio = client.get(stage["clip"]["audio_url"])
            assert client.get(_export(client, stage["clip"])["audio_url"]).content == audio.content
        retried = run(client, "preview", {"voice_ids": ["beta_voice"], "text": "Keep the successful audio."})
        assert retried["state"] == "done"
        assert client.get(alpha["clip"]["audio_url"]).status_code == 200


def test_a_programming_error_while_capturing_a_reference_is_not_hidden_as_a_voice_error(tmp_path, monkeypatch):
    library = tmp_path / "voices"
    seed_voice(library, "alpha_voice")
    open_directory = library_store.os.open

    def open_reference_directory(path, flags, *args, **kwargs):
        if path == library / "alpha_voice":
            raise TypeError("Synthetic non-I/O failure.")
        return open_directory(path, flags, *args, **kwargs)

    monkeypatch.setattr(library_store.os, "open", open_reference_directory)
    with TestClient(studio_app(tmp_path), base_url=BASE_URL) as client, pytest.raises(TypeError, match="non-I/O"):
        client.post(
            "/api/jobs/preview", json={"client_key": "bug", "request": {"voice_ids": ["alpha_voice"], "text": "x"}}
        )
