"""Effective performance identity and preconditions through the real HTTP surface."""

import pytest
from fakes.engine import FakeEngine, repinned
from fastapi.testclient import TestClient
from helpers import MOCK_AUDIO, make_design_draft, save_voice, seed_voice
from studio_app import BASE_URL, run, studio_app


@pytest.fixture
def studio(tmp_path):
    library = tmp_path / "library"
    seed_voice(library)
    engine = FakeEngine()
    with TestClient(studio_app(tmp_path, engine, library=library), base_url=BASE_URL) as client:
        yield client, library, engine


def selected_input(client):
    voice = client.get("/api/voices").json()[0]
    model = client.get("/api/ui-config").json()
    return {
        "voice_id": voice["id"],
        "text": "  Keep the actual words.  ",
        "language": voice["language"],
        "expected_reference": {key: voice[key] for key in ("reference_sha256", "reference_text_sha256")},
        "expected_model": {key: model[key] for key in ("base_model_id", "base_model_revision")},
    }


def as_preview(request):
    """The same selection as a preview job's request: one voice, its reference expected by id."""
    voice_id = request["voice_id"]
    return {
        "voice_ids": [voice_id],
        "text": request["text"],
        "language": request["language"],
        "expected_references": {voice_id: request["expected_reference"]},
        "expected_model": request["expected_model"],
    }


def test_preview_returns_effective_input_and_export_keeps_it(studio):
    client, _library, engine = studio
    request = selected_input(client)
    clip = run(client, "preview", as_preview(request))["stages"][0]["clip"]
    assert clip["input"] == {
        "voice_id": request["voice_id"],
        "text": request["text"].strip(),
        "language": "English",
        **request["expected_reference"],
        **request["expected_model"],
    }
    [speak] = engine.arguments("speak")
    assert (speak["text"], speak["revision"]) == (clip["input"]["text"], clip["input"]["base_model_revision"])
    artifact = client.post(f"/api/jobs/{clip['job_id']}/stages/0/export").json()["record"]
    for key, value in clip["input"].items():
        assert artifact[key] == value


@pytest.mark.parametrize("route", ["preview", "render"])
@pytest.mark.parametrize("changed", ["audio", "transcript", "model"])
def test_changed_selection_fails_before_inference(studio, route, changed):
    client, library, engine = studio
    request = selected_input(client)
    if changed == "model":
        engine.catalogue = repinned("base", revision="f" * 40)
    else:
        save_voice(
            library,
            make_design_draft(reference_text="A different transcript." if changed == "transcript" else "Hello world."),
            MOCK_AUDIO + (0.2 if changed == "audio" else 0),
            24000,
            overwrite=True,
        )
    view = run(client, route, as_preview(request) if route == "preview" else request)
    assert view["state"] == "failed"
    error = view["stages"][0]["error"]
    assert error["code"] == "input_conflict"
    assert "Refresh" in error["message"]
    assert engine.calls == []


def test_display_name_change_does_not_invalidate_selection(studio):
    client, library, engine = studio
    request = selected_input(client)
    save_voice(library, make_design_draft(name="Renamed narrator"), MOCK_AUDIO, 24000, overwrite=True)
    assert run(client, "preview", as_preview(request))["state"] == "done"
    assert len(engine.calls) == 1


def test_compare_resolves_saved_languages_and_carries_each_reference(studio):
    client, library, engine = studio
    save_voice(library, make_design_draft("second", language="Italian"), MOCK_AUDIO, 24000)
    voices = client.get("/api/voices").json()
    view = run(
        client,
        "preview",
        {
            "voice_ids": [voice["id"] for voice in voices],
            "text": "Say this.",
            "expected_references": {
                voice["id"]: {key: voice[key] for key in ("reference_sha256", "reference_text_sha256")}
                for voice in voices
            },
            "expected_model": selected_input(client)["expected_model"],
            "expected_languages": {voice["id"]: voice["language"] for voice in voices},
        },
    )
    assert [stage["clip"]["input"]["language"] for stage in view["stages"]] == ["English", "Italian"]
    assert [speak["language"] for speak in engine.arguments("speak")] == ["English", "Italian"]


def test_compare_rejects_changed_saved_language_before_runtime_admission(studio):
    client, library, engine = studio
    selected = selected_input(client)
    save_voice(library, make_design_draft(language="Italian"), MOCK_AUDIO, 24000, overwrite=True)
    view = run(
        client,
        "preview",
        {
            "voice_ids": [selected["voice_id"]],
            "text": selected["text"],
            "expected_references": {selected["voice_id"]: selected["expected_reference"]},
            "expected_model": selected["expected_model"],
            "expected_languages": {selected["voice_id"]: selected["language"]},
        },
    )
    stage = view["stages"][0]
    assert stage["clip"] is None
    assert stage["error"]["code"] == "input_conflict"
    assert "language changed" in stage["error"]["message"]
    assert engine.calls == []


def test_compare_rejects_invalid_expected_language_without_inference(studio):
    client, _library, engine = studio
    view = run(
        client,
        "preview",
        {"voice_ids": ["test_voice"], "text": "Say this.", "expected_languages": {"test_voice": "not-a-language"}},
    )
    assert view["stages"][0]["error"]["code"] == "invalid_input"
    assert engine.calls == []
