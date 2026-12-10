"""Deleting a voice from the Studio removes only the voice the page read, once per key; a repeat whose answer was
lost is answered from the first delete's record and never removes a voice saved again under that name since."""

import hashlib
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers import make_design_draft, save_voice, seed_voice
from studio_app import studio_client

from voices.edge import service
from voices.jobs.runner import KEEP_ENDED
from voices.store.publication_journal import JOURNAL_DIRECTORY


@pytest.fixture
def studio(tmp_path: Path):
    seed_voice(tmp_path / "voices", "calm")
    seed_voice(tmp_path / "voices", "bright")
    with studio_client(tmp_path) as client:
        yield client


def _generation(client: TestClient, voice_id: str) -> str:
    [summary] = [voice for voice in client.get("/api/voices").json() if voice["id"] == voice_id]
    return summary["generation"]


def _delete(client: TestClient, voice_id: str, generation: str, key: str):
    return client.delete(f"/api/voices/{voice_id}", params={"generation": generation, "client_key": key})


def _saved_again(library: Path, voice_id: str) -> None:
    """Save another voice under ``voice_id``, made a day later, as a person saving a new voice by that name would."""
    save_voice(library, make_design_draft(voice_id, created_at="2026-04-09T12:00:00Z"), overwrite=True)


def _voices(client: TestClient) -> list[str]:
    return sorted(voice["id"] for voice in client.get("/api/voices").json())


def _receipts(library: Path) -> list[str]:
    return sorted(entry.name for entry in (library / JOURNAL_DIRECTORY).glob("delete.*.json"))


def test_a_repeated_delete_is_answered_from_its_record_and_spares_the_voice_saved_since(studio, tmp_path):
    """Before, a delete named only the voice: its repeat, after the answer was lost, removed the newer voice."""
    library = tmp_path / "voices"
    read = _generation(studio, "calm")
    assert _delete(studio, "calm", read, "delete-1").status_code == 204
    _saved_again(library, "calm")
    newer = _generation(studio, "calm")

    repeated = _delete(studio, "calm", read, "delete-1")

    assert repeated.status_code == 204
    assert newer != read
    assert _generation(studio, "calm") == newer


def test_a_delete_of_a_voice_saved_again_since_it_was_read_is_refused_untouched(studio, tmp_path):
    read = _generation(studio, "calm")
    _saved_again(tmp_path / "voices", "calm")
    newer = _generation(studio, "calm")

    refused = _delete(studio, "calm", read, "delete-2")

    assert refused.status_code == 409
    assert refused.json()["error_code"] == "PublicationConflictError"
    assert "saved again after it was read" in refused.json()["detail"]
    assert _generation(studio, "calm") == newer


def test_one_key_deletes_one_voice(studio):
    assert _delete(studio, "calm", _generation(studio, "calm"), "delete-3").status_code == 204
    bright = _generation(studio, "bright")

    reused = _delete(studio, "bright", bright, "delete-3")

    assert reused.status_code == 409
    assert _generation(studio, "bright") == bright


@pytest.mark.parametrize("missing", ["generation", "client_key"])
def test_a_delete_names_the_voice_it_read_and_its_key(studio, missing):
    params = {"generation": _generation(studio, "calm"), "client_key": "delete-4"}
    del params[missing]

    refused = studio.delete("/api/voices/calm", params=params)

    assert refused.status_code == 400
    assert _voices(studio) == ["bright", "calm"]


@pytest.mark.parametrize("generation", ["", "A" * 64, "a" * 63, "g" * 64])
def test_a_generation_is_a_record_digest(studio, generation):
    refused = _delete(studio, "calm", generation, "delete-5")

    assert refused.status_code == 400
    assert _voices(studio) == ["bright", "calm"]


def test_receipts_go_once_as_old_as_an_ended_job_and_a_late_repeat_still_spares_the_newer_voice(studio, tmp_path):
    library, context = tmp_path / "voices", studio.app.state.context
    read = _generation(studio, "calm")
    assert _delete(studio, "calm", read, "delete-6").status_code == 204
    _saved_again(library, "calm")
    assert len(_receipts(library)) == 1
    a_day_on = time.time() + KEEP_ENDED.total_seconds() + 60

    service.delete_voice(
        context, "bright", generation=_generation(studio, "bright"), client_key="delete-7", now=a_day_on
    )
    late = _delete(studio, "calm", read, "delete-6")

    assert _receipts(library) == [f"delete.{hashlib.sha256(b'delete-7').hexdigest()[:32]}.json"]
    assert late.status_code == 409  # Its receipt is gone, so it is a new delete of a voice read before it changed.
    assert _voices(studio) == ["calm"]
