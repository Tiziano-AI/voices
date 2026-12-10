import threading
import time
from pathlib import Path
from unittest.mock import patch

from fakes.engine import FAKE_TRANSCRIPT, FakeEngine
from fastapi.testclient import TestClient
from helpers import MOCK_AUDIO, seed_voice
from studio_app import decoder, finished, preview, review, run, studio_client, submit

from voices.home import current_home

DESIGN_ROW = {
    "name": "Noir Narrator",
    "voice_id": "noir_narrator",
    "instruct": "Low, smoky, restrained authority.",
    "text": "Control is not the absence of feeling.",
    "language": "English",
}


def _client(tmp_path: Path, engine: FakeEngine | None = None) -> tuple[TestClient, Path, Path]:
    return studio_client(tmp_path, engine), tmp_path / "voices", tmp_path / "outputs"


def test_ui_config_exposes_guided_scripts(tmp_path: Path):
    client, _library, _out_dir = _client(tmp_path)

    with client:
        response = client.get("/api/ui-config")

    assert response.status_code == 200
    payload = response.json()
    assert payload["home"] == current_home()
    assert payload["default_language"] == "English"
    assert "English" in payload["supported_languages"]
    assert "English" in payload["guided_scripts"]


def test_list_and_detail_project_saved_voice(tmp_path: Path):
    client, library, _out_dir = _client(tmp_path)
    seed_voice(library, "deep_voice")

    with client:
        list_response = client.get("/api/voices")
        detail_response = client.get("/api/voices/deep_voice")
        audio_response = client.get("/api/voices/deep_voice/reference-audio")

    assert list_response.status_code == 200
    assert list_response.json()[0]["id"] == "deep_voice"
    assert detail_response.status_code == 200
    assert detail_response.json()["record"]["id"] == "deep_voice"
    assert audio_response.status_code == 200
    assert audio_response.headers["content-type"] == "audio/wav"


def test_a_preview_job_keeps_its_take_for_the_studio_and_writes_no_output(tmp_path: Path):
    engine = FakeEngine()
    client, library, out_dir = _client(tmp_path, engine)
    seed_voice(library, "deep_voice")

    with client:
        clip = preview(client, "deep_voice", text="We proceed at dawn.", language="English")
        audio_response = client.get(clip["audio_url"])

    assert clip["kind"] == "generated"
    assert clip["id"] == f"{clip['job_id']}.0"
    assert audio_response.status_code == 200
    assert audio_response.headers["content-type"] == "audio/wav"
    assert not out_dir.exists()
    assert len(engine.arguments("speak")) == 1


def test_a_compare_is_one_preview_job_with_a_take_per_voice_in_order(tmp_path: Path):
    engine = FakeEngine()
    client, library, out_dir = _client(tmp_path, engine)
    seed_voice(library, "alpha_voice")
    seed_voice(library, "beta_voice")

    with client:
        view = run(client, "preview", {"voice_ids": ["alpha_voice", "beta_voice"], "text": "Same line."})

    assert view["state"] == "done"
    assert [stage["clip"]["voice_id"] for stage in view["stages"]] == ["alpha_voice", "beta_voice"]
    assert not out_dir.exists()
    assert len(engine.arguments("speak")) == 2


def test_a_render_job_publishes_its_pair_and_shows_where(tmp_path: Path):
    engine = FakeEngine()
    client, library, out_dir = _client(tmp_path, engine)
    seed_voice(library, "deep_voice")

    with client:
        view = run(client, "render", {"voice_id": "deep_voice", "text": "Ship it.", "language": "English"})
        artifact = view["stages"][0]["artifact"]
        wav_response = client.get(artifact["audio_url"])
        sidecar_response = client.get(artifact["sidecar_url"])

    assert view["state"] == "done"
    assert artifact["record"]["voice_id"] == "deep_voice"
    assert wav_response.status_code == 200
    assert sidecar_response.status_code == 200
    assert (out_dir / "deep_voice").exists()
    assert len(engine.arguments("speak")) == 1


def test_output_download_rejects_symlinked_file(tmp_path: Path):
    client, _library, out_dir = _client(tmp_path)
    voice_out_dir = out_dir / "deep_voice"
    voice_out_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside.json"
    outside_file.write_text('{"secret": true}', encoding="utf-8")
    (voice_out_dir / "20260408T120000Z__leak.json").symlink_to(outside_file)

    with client:
        response = client.get("/api/outputs/deep_voice/20260408T120000Z__leak.json")

    assert response.status_code == 400
    assert response.json()["error_code"] == "InvalidInputError"


def test_output_download_rejects_symlinked_output_directory(tmp_path: Path):
    client, _library, out_dir = _client(tmp_path)
    real_dir = out_dir / "real_voice"
    real_dir.mkdir(parents=True)
    (real_dir / "20260408T120000Z__clip.wav").write_bytes(b"RIFF")
    (out_dir / "alias_voice").symlink_to(real_dir, target_is_directory=True)

    with client:
        response = client.get("/api/outputs/alias_voice/20260408T120000Z__clip.wav")

    assert response.status_code == 400
    assert response.json()["error_code"] == "InvalidInputError"


def test_output_download_rejects_symlinked_output_root(tmp_path: Path):
    real_out_dir = tmp_path / "real-outputs"
    real_out_dir.mkdir()
    out_dir = tmp_path / "outputs"
    out_dir.symlink_to(real_out_dir, target_is_directory=True)
    voice_out_dir = real_out_dir / "deep_voice"
    voice_out_dir.mkdir()
    (voice_out_dir / "20260408T120000Z__clip.wav").write_bytes(b"RIFF")
    client = studio_client(tmp_path, out_dir=out_dir)

    with client:
        response = client.get("/api/outputs/deep_voice/20260408T120000Z__clip.wav")

    assert response.status_code == 400
    assert response.json()["error_code"] == "InvalidInputError"


def test_output_download_rejects_non_artifact_filename(tmp_path: Path):
    client, _library, out_dir = _client(tmp_path)
    voice_out_dir = out_dir / "deep_voice"
    voice_out_dir.mkdir(parents=True)
    (voice_out_dir / "private.txt").write_text("secret=1", encoding="utf-8")

    with client:
        response = client.get("/api/outputs/deep_voice/private.txt")

    assert response.status_code == 400
    assert response.json()["error_code"] == "RequestValidationError"


def test_mutating_request_rejects_cross_origin(tmp_path: Path):
    engine = FakeEngine()
    client, library, _out_dir = _client(tmp_path, engine)

    with client:
        response = client.post(
            "/api/jobs/design",
            json={"client_key": "evil", "request": {"rows": [DESIGN_ROW]}},
            headers={"Origin": "https://evil.example"},
        )
        kept = client.get("/api/jobs").json()

    assert response.status_code == 403
    assert response.json()["error_code"] == "RequestNotAdmitted"
    assert kept == []
    assert not (library / "noir_narrator").exists()
    assert engine.calls == []


def test_mutating_request_rejects_malformed_loopback_origin(tmp_path: Path):
    engine = FakeEngine()
    client, _library, _out_dir = _client(tmp_path, engine)

    with client:
        response = client.post(
            "/api/jobs/design",
            json={"client_key": "malformed", "request": {"rows": [DESIGN_ROW]}},
            headers={"Origin": "http://localhost:notaport"},
        )

    assert response.status_code == 403
    assert response.json()["error_code"] == "RequestNotAdmitted"
    assert engine.calls == []


def test_a_design_job_saves_the_voice_under_the_id_its_name_suggests(tmp_path: Path):
    engine = FakeEngine()
    client, library, _out_dir = _client(tmp_path, engine)
    seed_voice(library, "noir-narrator")
    row = {key: value for key, value in DESIGN_ROW.items() if key != "voice_id"}

    with client:
        view = run(client, "design", {"rows": [row]})

    assert view["state"] == "done"
    assert view["stages"][0]["voice_id"] == "noir-narrator-2"
    assert (library / "noir-narrator-2" / "voice.json").exists()
    assert len(engine.arguments("design")) == 1


def test_a_running_job_does_not_block_other_requests(tmp_path: Path):
    library = tmp_path / "voices"
    seed_voice(library, "deep_voice")
    release = threading.Event()
    engine = FakeEngine(speak=lambda **_arguments: release.wait(10) and engine.audio())
    client, _library, _out_dir = _client(tmp_path, engine)

    with client:
        view = submit(client, "preview", {"voice_ids": ["deep_voice"], "text": "We proceed at dawn."})
        while client.get(f"/api/jobs/{view['id']}").json()["state"] != "running":
            time.sleep(0.01)
        started_at = time.perf_counter()
        config_response = client.get("/api/ui-config")
        elapsed = time.perf_counter() - started_at
        release.set()
        assert finished(client, view)["state"] == "done"

    assert config_response.status_code == 200
    assert elapsed < 0.2


def test_a_reviewed_take_is_transcribed_then_saved_once_as_a_clone_voice(tmp_path: Path):
    engine = FakeEngine()
    client, library, _out_dir = _client(tmp_path, engine)
    save = {"voice_id": "stage-voice", "name": "Stage Voice", "transcript": "Approved transcript.", "overwrite": False}

    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()) as decode,
        patch("voices.workflow.clone_voice.convert_to_reference_audio", return_value=MOCK_AUDIO),
        client,
    ):
        view = finished(client, review(client, name="Stage Voice", review_policy="import"))
        draft = view["stages"][0]["review"]
        take = client.get(draft["audio_url"])
        saved = client.post("/api/clone/save", json={"review_job_id": view["id"], **save})
        repeated = client.post("/api/clone/save", json={"review_job_id": view["id"], **save})
        renamed = client.post("/api/clone/save", json={"review_job_id": view["id"], **save, "voice_id": "other"})
        after = client.get(f"/api/jobs/{view['id']}").json()

    assert view["state"] == "done"
    assert draft["transcript"] == FAKE_TRANSCRIPT
    assert draft["suggested_voice_id"] == "stage-voice"
    assert take.status_code == 200 and take.content.startswith(b"RIFF")
    assert not decode.call_args.args[1].parent.exists(), "The upload's attempt folder ends with its request."
    assert saved.status_code == 200
    assert saved.json()["record"]["source"]["kind"] == "clone"
    assert repeated.status_code == 200 and repeated.json() == saved.json()
    assert renamed.status_code == 409 and renamed.json()["error_code"] == "InputConflictError"
    assert after["stages"][0]["voice_id"] == "stage-voice"
    assert [entry.name for entry in library.iterdir() if not entry.name.startswith(".")] == ["stage-voice"]
    assert len(engine.arguments("recognize")) == 1


def test_a_supplied_transcript_is_reviewed_without_the_engine(tmp_path: Path):
    engine = FakeEngine()
    client, _library, _out_dir = _client(tmp_path, engine)

    with patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()), client:
        view = finished(client, review(client, transcript="Read aloud.", review_policy="record_guided"))

    assert view["stages"][0]["review"]["transcript"] == "Read aloud."
    assert engine.calls == []


def test_clone_review_rejects_blank_multipart_fields_as_json_error(tmp_path: Path):
    client, _library, _out_dir = _client(tmp_path)
    source_audio = tmp_path / "source.wav"
    source_audio.write_bytes(b"RIFF" + b"\x00" * 200)

    with client:
        with source_audio.open("rb") as input_file:
            response = client.post(
                "/api/jobs/review",
                files={"audio": ("source.wav", input_file, "audio/wav")},
                data={"client_key": "blank", "language": "English", "transcript": "   "},
            )

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error_code"] == "RequestValidationError"


def test_a_free_recording_too_short_is_refused_before_any_review_is_queued(tmp_path: Path):
    client, _library, _out_dir = _client(tmp_path)

    with patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder(seconds=2.0)), client:
        response = client.post(
            "/api/jobs/review",
            files={"audio": ("take.webm", b"RIFF")},
            data={"client_key": "short", "language": "English", "review_policy": "record_free"},
        )
        kept = client.get("/api/jobs").json()

    assert response.status_code == 400
    assert response.json() == {
        "error_code": "InvalidInputError",
        "detail": "Recorded take must be at least 3s before transcript review.",
    }
    assert kept == []


def test_delete_voice_updates_library(tmp_path: Path):
    client, library, _out_dir = _client(tmp_path)
    voice = seed_voice(library, "discard_me")

    with client:
        listed = client.get("/api/voices").json()
        params = {"generation": voice.generation, "client_key": "delete-discard_me"}
        delete_response = client.delete("/api/voices/discard_me", params=params)
        list_response = client.get("/api/voices")

    assert [summary["generation"] for summary in listed] == [voice.generation]
    assert delete_response.status_code == 204
    assert delete_response.content == b""
    assert list_response.json() == []


def test_invalid_library_returns_conflict(tmp_path: Path):
    client, library, _out_dir = _client(tmp_path)
    broken = library / "Bad-ID"
    broken.mkdir(parents=True)
    (broken / "voice.json").write_text("{}", encoding="utf-8")
    (broken / "reference.txt").write_text("Hello world.", encoding="utf-8")
    (broken / "reference.wav").write_bytes(b"RIFF" + b"\x00" * 200)

    with client:
        response = client.get("/api/voices")

    assert response.status_code == 409
    assert response.json()["error_code"] == "LibraryIntegrityError"


def test_invalid_library_returns_conflict_for_non_directory_entry(tmp_path: Path):
    client, library, _out_dir = _client(tmp_path)
    library.mkdir(parents=True)
    (library / "ghost_voice").write_text("not a directory", encoding="utf-8")

    with client:
        response = client.get("/api/voices")

    assert response.status_code == 409
    assert response.json()["error_code"] == "LibraryIntegrityError"
