"""Loopback API behaviour of prompt-pack batch design: validation, dry-run rows and what a real run designs."""

from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import MOCK_AUDIO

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


@patch("voices.workflow.design_voice.design_reference_audio", return_value=(MOCK_AUDIO, 24000))
def test_batch_dry_run_language_is_the_language_the_real_run_designs_in(mock_design_audio, tmp_path: Path):
    client, library = _client(tmp_path)
    prompt_pack = (
        b'{"id":"own_language","instruct":"A ferry deckhand calling boarding.","text":"Cars board first.",'
        b'"language":"Italian"}\n'
        b'{"id":"batch_language","instruct":"A bookseller recommending one novel.","text":"This one stays."}\n'
        b'{"id":"null_language","instruct":"A keeper reading the log.","text":"Wind from the west.","language":null}\n'
        b'{"id":"no_text","instruct":"A museum guide at the first case."}\n'
    )

    def post(dry_run: bool) -> httpx.Response:
        return client.post(
            "/api/design/batch",
            files={"file": ("pack.jsonl", prompt_pack, "application/jsonl")},
            data={"language": "German", "dry_run": str(dry_run).lower()},
        )

    with client:
        dry = post(dry_run=True)
        dry_saved = sorted(path.name for path in library.iterdir()) if library.exists() else []
        dry_generated = mock_design_audio.call_count
        real = post(dry_run=False)

    assert dry.status_code == 200
    dry_rows = dry.json()["rows"]
    assert [(row["voice_id"], row["language"], row["reference_text"]) for row in dry_rows] == [
        ("own_language", "Italian", "Cars board first."),
        ("batch_language", "German", "This one stays."),
        ("null_language", "German", "Wind from the west."),
        ("no_text", "German", None),
    ]
    assert dry_saved == []
    assert dry_generated == 0
    designed_languages = [call.kwargs["language"] for call in mock_design_audio.call_args_list]
    assert designed_languages == [row["language"] for row in dry_rows if row["reference_text"]]
    assert real.status_code == 200
    assert [(row["voice_id"], row["status"], row["detail"]) for row in real.json()["rows"]] == [
        ("own_language", "ok", "Created"),
        ("batch_language", "ok", "Created"),
        ("null_language", "ok", "Created"),
        ("no_text", "error", MISSING_BATCH_REFERENCE_TEXT),
    ]
    assert not (library / "no_text").exists()
