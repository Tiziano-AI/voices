"""Loopback API behaviour of prompt-pack batch design: validation, dry-run rows and what a real run designs."""

from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import MOCK_AUDIO, seed_voice

from voices import config
from voices.edge.app import create_edge_app
from voices.edge.service import MISSING_BATCH_REFERENCE_TEXT, MISSING_TXT_SHARED_TEXT


def _client(tmp_path: Path) -> tuple[TestClient, Path]:
    library = tmp_path / "voices"
    app = create_edge_app(library=library, out_dir=tmp_path / "outputs", web_dist=None)
    return TestClient(app, base_url="http://127.0.0.1:8765"), library


def test_batch_design_rejects_blank_shared_text_as_json_error(tmp_path: Path):
    client, _library = _client(tmp_path)
    prompt_pack = b'{"id":"dry_voice","name":"Dry Voice","instruct":"Warm narrator","text":"Hello."}\n'

    with client:
        response = client.post(
            "/api/design/batch",
            files={"file": ("pack.jsonl", prompt_pack, "application/jsonl")},
            data={"language": "English", "text": "   ", "dry_run": "true"},
        )

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error_code"] == "RequestValidationError"


def test_txt_pack_without_shared_text_is_refused_in_the_studios_words(tmp_path: Path):
    client, library = _client(tmp_path)

    with client:
        response = client.post(
            "/api/design/batch",
            files={"file": ("pack.txt", b"A ferry deckhand calling boarding.\n", "text/plain")},
            data={"language": "English", "dry_run": "true"},
        )

    assert response.status_code == 400
    assert response.json()["error_code"] == "InvalidPromptFileError"
    assert response.json()["detail"] == MISSING_TXT_SHARED_TEXT
    assert not library.exists() or not any(library.iterdir())


def test_batch_design_rejects_oversized_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client, _library = _client(tmp_path)
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 8)

    with client:
        upload = b'{"id":"v","instruct":"Warm narrator","text":"Hello."}\n'
        response = client.post(
            "/api/design/batch",
            files={"file": ("pack.jsonl", upload, "application/jsonl")},
            data={"language": "English", "dry_run": "true"},
        )

    assert response.status_code == 400
    assert response.json()["error_code"] == "InvalidInputError"


def _post_pack(client: TestClient, pack: bytes, **data: str) -> httpx.Response:
    return client.post("/api/design/batch", files={"file": ("pack.jsonl", pack, "application/jsonl")}, data=data)


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_batch_dry_run_shows_the_line_and_language_the_real_run_designs_with(mock_design_audio, tmp_path: Path):
    """Row by row, the dry run's reference text and language are what generation receives, with Shared text set."""
    client, library = _client(tmp_path)
    prompt_pack = (
        b'{"id":"own_language","instruct":"A ferry deckhand calling boarding.","language":"Italian"}\n'
        b'{"id":"own_text","instruct":"A bookseller recommending one novel.","text":"This one stays."}\n'
        b'{"id":"null_text","instruct":"A keeper reading the log.","text":null,"language":null}\n'
    )
    form = {"language": "German", "text": "  Shared line.  "}

    with client:
        dry = _post_pack(client, prompt_pack, **form, dry_run="true")
        dry_saved = sorted(path.name for path in library.iterdir()) if library.exists() else []
        dry_generated = mock_design_audio.call_count
        real = _post_pack(client, prompt_pack, **form, dry_run="false")

    assert dry.status_code == 200
    dry_rows = dry.json()["rows"]
    assert [(row["voice_id"], row["reference_text"], row["language"]) for row in dry_rows] == [
        ("own_language", "Shared line.", "Italian"),
        ("own_text", "This one stays.", "German"),
        ("null_text", "Shared line.", "German"),
    ]
    assert (dry_saved, dry_generated) == ([], 0)
    generated = [(call.kwargs["text"], call.kwargs["language"]) for call in mock_design_audio.call_args_list]
    assert generated == [(row["reference_text"], row["language"]) for row in dry_rows]
    assert real.status_code == 200
    assert [(row["voice_id"], row["status"]) for row in real.json()["rows"]] == [
        ("own_language", "ok"),
        ("own_text", "ok"),
        ("null_text", "ok"),
    ]


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_a_row_without_reference_text_is_marked_then_fails_alone(mock_design_audio, tmp_path: Path):
    client, library = _client(tmp_path)
    prompt_pack = (
        b'{"id":"with_text","instruct":"A bookseller recommending one novel.","text":"This one stays."}\n'
        b'{"id":"no_text","instruct":"A museum guide at the first case."}\n'
    )

    with client:
        dry = _post_pack(client, prompt_pack, language="English", dry_run="true")
        real = _post_pack(client, prompt_pack, language="English", dry_run="false")

    assert [row["reference_text"] for row in dry.json()["rows"]] == ["This one stays.", None]
    assert [(row["voice_id"], row["status"], row["detail"]) for row in real.json()["rows"]] == [
        ("with_text", "ok", "Created"),
        ("no_text", "error", MISSING_BATCH_REFERENCE_TEXT),
    ]
    assert mock_design_audio.call_count == 1
    assert not (library / "no_text").exists()


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_batch_dry_run_says_what_saving_each_id_would_do(mock_design_audio, tmp_path: Path):
    """The dry run applies the real run's rule: a saved id is refused without Overwrite matches, replaced with it."""
    client, library = _client(tmp_path)
    seed_voice(library, "night_porter")
    saved = (library / "night_porter" / "voice.json").read_bytes()
    prompt_pack = (
        b'{"id":"harbour_pilot","instruct":"A harbour pilot at dawn.","text":"Keep her on the red buoys."}\n'
        b'{"id":"night_porter","instruct":"A night porter at the desk.","text":"The lift is past the stairs."}\n'
    )

    with client:
        refused = _post_pack(client, prompt_pack, language="English", dry_run="true")
        replaced = _post_pack(client, prompt_pack, language="English", dry_run="true", overwrite="true")
        real = _post_pack(client, prompt_pack, language="English", dry_run="false")

    assert [(row["voice_id"], row["save"]) for row in refused.json()["rows"]] == [
        ("harbour_pilot", "create"),
        ("night_porter", "refuse"),
    ]
    assert [row["save"] for row in replaced.json()["rows"]] == ["create", "replace"]
    assert [(row["voice_id"], row["status"], row["detail"]) for row in real.json()["rows"]] == [
        ("harbour_pilot", "ok", "Created"),
        ("night_porter", "error", "Voice 'night_porter' already exists. Tick \"Overwrite matches\" to replace it."),
    ]
    assert [call.kwargs["text"] for call in mock_design_audio.call_args_list] == ["Keep her on the red buoys."]
    assert (library / "night_porter" / "voice.json").read_bytes() == saved


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_the_design_form_names_its_own_overwrite_checkbox(mock_design_audio, tmp_path: Path):
    client, library = _client(tmp_path)
    seed_voice(library, "night_porter")

    with client:
        response = client.post(
            "/api/design",
            json={
                "name": "Night Porter",
                "voice_id": "night_porter",
                "instruct": "A night porter at the desk.",
                "text": "The lift is past the stairs.",
                "language": "English",
                "overwrite": False,
            },
        )

    assert response.status_code == 400
    assert response.json() == {
        "error_code": "VoiceAlreadyExistsError",
        "detail": "Voice 'night_porter' already exists. Tick \"Overwrite existing voice\" to replace it.",
    }
    mock_design_audio.assert_not_called()
