"""Prompt packs through the Studio: parsing says what each row would design, and a design job designs exactly that."""

from pathlib import Path

import httpx
import pytest
from fakes.engine import FakeEngine
from fastapi.testclient import TestClient
from helpers import seed_voice
from studio_app import run, studio_client

from voices import config
from voices.edge.service import MISSING_TXT_SHARED_TEXT


def _client(tmp_path: Path, engine: FakeEngine | None = None) -> tuple[TestClient, Path]:
    return studio_client(tmp_path, engine), tmp_path / "voices"


def _post_pack(client: TestClient, pack: bytes, **data: str) -> httpx.Response:
    return client.post("/api/design/pack", files={"file": ("pack.jsonl", pack, "application/jsonl")}, data=data)


def _design(client: TestClient, rows: list[dict], overwrite: bool = False) -> dict:
    """Design the parsed rows that have a reference line, as the Studio does."""
    design_rows = [
        {
            "voice_id": row["voice_id"],
            "name": row["name"],
            "instruct": row["instruct"],
            "text": row["reference_text"],
            "language": row["language"],
        }
        for row in rows
        if row["reference_text"]
    ]
    return run(client, "design", {"rows": design_rows, "overwrite": overwrite})


def test_a_blank_shared_text_is_refused_as_a_json_error(tmp_path: Path):
    client, _library = _client(tmp_path)

    with client:
        response = _post_pack(client, b'{"id":"dry_voice","instruct":"Warm narrator"}\n', language="English", text="  ")

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error_code"] == "RequestValidationError"


def test_txt_pack_without_shared_text_is_refused_in_the_studios_words(tmp_path: Path):
    client, library = _client(tmp_path)

    with client:
        response = client.post(
            "/api/design/pack",
            files={"file": ("pack.txt", b"A ferry deckhand calling boarding.\n", "text/plain")},
            data={"language": "English"},
        )

    assert response.status_code == 400
    assert response.json()["error_code"] == "InvalidPromptFileError"
    assert response.json()["detail"] == MISSING_TXT_SHARED_TEXT
    assert not library.exists() or not any(library.iterdir())


def test_an_oversized_pack_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client, _library = _client(tmp_path)
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 8)

    with client:
        response = _post_pack(client, b'{"id":"v","instruct":"Warm narrator","text":"Hello."}\n', language="English")

    assert response.status_code == 400
    assert response.json()["error_code"] == "InvalidInputError"


def test_parsed_rows_show_the_line_and_language_the_design_job_designs_with(tmp_path: Path):
    """Row by row, the parsed reference text and language are what generation receives, with Shared text set."""
    engine = FakeEngine()
    client, library = _client(tmp_path, engine)
    prompt_pack = (
        b'{"id":"own_language","instruct":"A ferry deckhand calling boarding.","language":"Italian"}\n'
        b'{"id":"own_text","instruct":"A bookseller recommending one novel.","text":"This one stays."}\n'
        b'{"id":"null_text","instruct":"A keeper reading the log.","text":null,"language":null}\n'
    )

    with client:
        parsed = _post_pack(client, prompt_pack, language="German", text="  Shared line.  ")
        parsed_saved = sorted(path.name for path in library.iterdir()) if library.exists() else []
        rows = parsed.json()
        view = _design(client, rows)

    assert parsed.status_code == 200
    assert [(row["voice_id"], row["name"], row["reference_text"], row["language"]) for row in rows] == [
        ("own_language", "Own Language", "Shared line.", "Italian"),
        ("own_text", "Own Text", "This one stays.", "German"),
        ("null_text", "Null Text", "Shared line.", "German"),
    ]
    assert parsed_saved == []
    generated = [(call["text"], call["language"]) for call in engine.arguments("design")]
    assert generated == [(row["reference_text"], row["language"]) for row in rows]
    assert view["state"] == "done"
    assert [stage["voice_id"] for stage in view["stages"]] == ["own_language", "own_text", "null_text"]


def test_a_row_without_reference_text_is_marked_and_a_job_row_without_one_fails_alone(tmp_path: Path):
    engine = FakeEngine()
    client, library = _client(tmp_path, engine)
    prompt_pack = (
        b'{"id":"with_text","instruct":"A bookseller recommending one novel.","text":"This one stays."}\n'
        b'{"id":"no_text","instruct":"A museum guide at the first case."}\n'
    )

    with client:
        rows = _post_pack(client, prompt_pack, language="English").json()
        rows_for_job = [{key: row[key] for key in ("voice_id", "instruct", "language")} for row in rows]
        rows_for_job[0]["text"] = rows[0]["reference_text"]
        view = run(client, "design", {"rows": rows_for_job})

    assert [row["reference_text"] for row in rows] == ["This one stays.", None]
    assert [(stage["state"], stage["error"]) for stage in view["stages"]] == [
        ("done", None),
        (
            "failed",
            {"code": "invalid_input", "message": "No reference text: give this voice its own line or a shared one."},
        ),
    ]
    assert len(engine.arguments("design")) == 1
    assert not (library / "no_text").exists()


def test_parsing_says_what_saving_each_id_would_do_and_the_job_applies_it(tmp_path: Path):
    """Parsing applies the design job's rule: a saved id is refused without Overwrite matches, replaced with it."""
    engine = FakeEngine()
    client, library = _client(tmp_path, engine)
    seed_voice(library, "night_porter")
    saved = (library / "night_porter" / "voice.json").read_bytes()
    prompt_pack = (
        b'{"id":"harbour_pilot","instruct":"A harbour pilot at dawn.","text":"Keep her on the red buoys."}\n'
        b'{"id":"night_porter","instruct":"A night porter at the desk.","text":"The lift is past the stairs."}\n'
    )

    with client:
        refused = _post_pack(client, prompt_pack, language="English").json()
        replaced = _post_pack(client, prompt_pack, language="English", overwrite="true").json()
        view = _design(client, refused)

    assert [(row["voice_id"], row["save"]) for row in refused] == [
        ("harbour_pilot", "create"),
        ("night_porter", "refuse"),
    ]
    assert [row["save"] for row in replaced] == ["create", "replace"]
    assert [(stage["state"], stage["error"]) for stage in view["stages"]] == [
        ("done", None),
        ("failed", {"code": "voice_already_exists", "message": "Voice 'night_porter' already exists."}),
    ]
    assert [call["text"] for call in engine.arguments("design")] == ["Keep her on the red buoys."]
    assert (library / "night_porter" / "voice.json").read_bytes() == saved
