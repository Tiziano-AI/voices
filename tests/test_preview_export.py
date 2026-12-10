"""Exact preview publication through the real local edge and output store."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from fakes.engine import FakeEngine, repinned
from fastapi.testclient import TestClient
from helpers import MOCK_AUDIO, seed_voice
from studio_app import BASE_URL, decoder, finished, review, studio_app
from studio_app import preview as run_preview

from voices.catalog import MAC
from voices.runtime_identity import RuntimeIdentity
from voices.store import durable
from voices.workflow import synthesize_voice


@pytest.fixture
def studio(tmp_path, monkeypatch):
    library, out = tmp_path / "library", tmp_path / "outputs"
    voice = seed_voice(library)
    audio = np.linspace(-0.4, 0.4, 2400, dtype=np.float32)
    identity = RuntimeIdentity(
        python="fixture-python",
        executable="/fixture/python",
        platform="fixture-platform",
        voices_version="fixture-version",
        source_sha256="b" * 64,
        packages={"mlx-audio": "fixture-version"},
    )
    engine = FakeEngine(runtime=identity, speak=lambda **_arguments: engine.audio(audio))
    monkeypatch.setattr(synthesize_voice, "utc_now", lambda: "2026-10-19T12:00:00Z")
    app = studio_app(tmp_path, engine, library=library, out_dir=out)
    with TestClient(app, base_url=BASE_URL) as client:
        yield client, app.state.context, voice, identity, engine


def preview(client):
    return run_preview(client, "test_voice", text="Keep this performance.")


def export_url(clip):
    return f"/api/jobs/{clip['job_id']}/stages/{clip['stage']}/export"


def test_export_keeps_exact_wav_and_generation_provenance_after_inputs_change(studio, monkeypatch):
    client, context, voice, identity, engine = studio
    model, revision = MAC.pins["base"]
    clip = preview(client)
    auditioned = client.get(clip["audio_url"]).content
    assert not context.out_dir.exists()
    engine.catalogue = repinned("base", model_id="different/model", revision="c" * 40)
    engine.runtime = identity.model_copy(update={"source_sha256": "e" * 64})
    monkeypatch.setattr(
        synthesize_voice, "load_voice_snapshot", MagicMock(side_effect=AssertionError("late reference"))
    )
    engine.handlers["speak"] = MagicMock(side_effect=AssertionError("export must not synthesize"))

    response = client.post(export_url(clip))
    assert response.status_code == 200, response.text
    artifact = response.json()
    assert client.get(artifact["audio_url"]).content == auditioned
    record = client.get(artifact["sidecar_url"]).json()
    assert record == artifact["record"]
    assert record["text"] == "Keep this performance."
    assert record["created_at"] == "2026-10-19T12:00:00Z"
    assert record["language"] == voice.language
    assert record["reference_sha256"] == voice.reference_sha256
    assert record["reference_text_sha256"] == voice.reference_text_sha256
    assert record["base_model_id"] == model
    assert record["base_model_revision"] == revision
    assert record["runtime"] == identity.model_dump(mode="json")
    assert len(engine.calls) == 1


def test_repeated_and_concurrent_export_reuses_one_persisted_pair(studio):
    client, context, _voice, _identity, engine = studio
    clip = preview(client)
    url = export_url(clip)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: client.post(url), range(8)))
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json() == responses[0].json() for response in responses)
    assert len(list(context.out_dir.rglob("*.wav"))) == 1
    assert len(list(context.out_dir.rglob("*.json"))) == 1
    assert len(engine.calls) == 1


def test_only_a_kept_preview_take_exports(studio, tmp_path):
    client, context, _voice, _identity, engine = studio
    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()),
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=MOCK_AUDIO),
    ):
        reviewed = finished(client, review(client))
    clip = preview(client)
    (tmp_path / "jobs" / clip["job_id"] / "stage-0.wav").unlink()
    refused = {
        "unknown": client.post("/api/jobs/0123456789abcdef0123456789abcdef/stages/0/export"),
        "review": client.post(f"/api/jobs/{reviewed['id']}/stages/0/export"),
        "no stage": client.post(f"/api/jobs/{clip['job_id']}/stages/3/export"),
        "lost audio": client.post(export_url(clip)),
    }
    assert {name: response.status_code for name, response in refused.items()} == {
        "unknown": 404,
        "review": 404,
        "no stage": 404,
        "lost audio": 409,
    }
    assert refused["lost audio"].json()["error_code"] == "JobRecordError"
    assert not context.out_dir.exists()
    assert len(engine.arguments("speak")) == 1


def test_a_restarted_studio_still_exports_the_take_once(tmp_path):
    seed_voice(tmp_path / "voices")
    engine = FakeEngine()
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        clip = run_preview(client, "test_voice")
        first = client.post(export_url(clip)).json()
    engine.handlers["speak"] = MagicMock(side_effect=AssertionError("a restart must not synthesize"))
    with TestClient(studio_app(tmp_path, engine), base_url=BASE_URL) as client:
        audio = client.get(clip["audio_url"])
        again = client.post(export_url(clip))
        job = client.get(f"/api/jobs/{clip['job_id']}").json()
    assert audio.status_code == 200
    assert again.status_code == 200 and again.json() == first
    assert job["stages"][0]["artifact"] == first
    assert len(list((tmp_path / "outputs").rglob("*.wav"))) == 1


def test_cross_origin_export_is_rejected_without_publication(studio):
    client, context, _voice, _identity, _engine = studio
    clip = preview(client)
    response = client.post(export_url(clip), headers={"Origin": "https://untrusted.example"})
    assert response.status_code == 403
    assert response.json()["error_code"] == "RequestNotAdmitted"
    assert not context.out_dir.exists()


def test_export_uses_output_root_safety_boundary(studio, tmp_path):
    client, context, _voice, _identity, _engine = studio
    clip = preview(client)
    outside = tmp_path / "outside"
    outside.mkdir()
    context.out_dir.symlink_to(outside, target_is_directory=True)
    response = client.post(export_url(clip))
    assert response.status_code == 400
    assert "must not be a symlink" in response.json()["detail"]
    assert list(outside.iterdir()) == []


def test_partial_copy_failure_cleans_staging_and_keeps_preview_retryable(studio, monkeypatch):
    client, context, _voice, _identity, _engine = studio
    clip = preview(client)
    write_file = durable.write_file

    def fail_wav_copy(dir_fd, name, data):
        if name.endswith(".wav"):
            write_file(dir_fd, name, data[:16])
            raise OSError("synthetic copy failure")
        write_file(dir_fd, name, data)

    monkeypatch.setattr(durable, "write_file", fail_wav_copy)
    with pytest.raises(OSError, match="synthetic copy failure"):
        client.post(export_url(clip))
    assert [path.name for path in (context.out_dir / "test_voice").iterdir()] == [".render.lock"]
    assert [path.name for path in (context.out_dir / ".publications").iterdir()] == [".lock"]
    monkeypatch.setattr(durable, "write_file", write_file)
    assert client.post(export_url(clip)).status_code == 200


def test_a_repeated_export_answers_with_the_pair_it_published_even_once_that_pair_is_gone(studio):
    """Before, a repeat read the outputs folder again, so a pair moved or removed since made the repeat fail."""
    client, context, _voice, _identity, engine = studio
    clip = preview(client)
    first = client.post(export_url(clip))
    for published in (context.out_dir / "test_voice").iterdir():
        published.unlink()

    repeated = client.post(export_url(clip))

    assert first.status_code == repeated.status_code == 200
    assert repeated.json() == first.json()
    assert list((context.out_dir / "test_voice").iterdir()) == []  # Nothing published again.
    assert len(engine.calls) == 1
