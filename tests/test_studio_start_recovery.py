"""A Studio finishes the saves a stop interrupted before it takes any work, under the lock that keeps a second Studio
out; one it cannot finish is shown, and the library and outputs still read.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from fakes.crashing_disk import disk_state
from fakes.engine import FakeEngine
from fastapi.testclient import TestClient
from helpers import seed_voice
from publication_scenarios import PUBLICATION_ID, RENDER_TIMESTAMP, VOICE_ID, crashed_before
from studio_app import BASE_URL, run, studio_client

from voices.domain.errors import StudioInUseError
from voices.edge.app import LaunchOptions, create_edge_app, launch_edge_server
from voices.edge.studio_jobs import hold_studio_jobs
from voices.store import publication, publication_render
from voices.store.output_store import list_output_artifacts

P = PUBLICATION_ID
NAME = f"{RENDER_TIMESTAMP}__hello-from-the-publication-test"
FOREIGN = b"saved by another writer"


@pytest.fixture(autouse=True)
def fixed_render_time(monkeypatch):
    monkeypatch.setattr(publication_render, "utc_now_compact", lambda: RENDER_TIMESTAMP)


def problems(client: TestClient) -> list[dict[str, str]]:
    response = client.get("/api/service")
    assert response.status_code == 200, response.text
    return response.json()["queue"]["problems"]


def test_a_studio_finishes_an_interrupted_save_under_its_lock_before_it_takes_work(tmp_path):
    library = crashed_before("new_voice", tmp_path, ("rename", "library", f".{P}.voice", VOICE_ID))
    outputs, state = tmp_path / "outputs", tmp_path / "state"
    recover_each, held = publication.recover_each, []

    def recovered_while_held(root: Path):
        with pytest.raises(StudioInUseError), hold_studio_jobs(library, outputs, state):
            pass  # A second Studio on this pair is refused while this one recovers.
        held.append(root)
        return recover_each(root)

    def hold(library_: Path, out_dir: Path):
        return hold_studio_jobs(library_, out_dir, state)

    launch = LaunchOptions(port=8765, open_browser=False, public_origin=None)
    served = []
    with (
        patch("voices.edge.app.resolve_web_dist", return_value=None),
        patch("voices.edge.app.hold_studio_jobs", hold),
        patch.object(publication, "recover_each", recovered_while_held),
        patch("voices.edge.app.uvicorn.run", lambda app, **_: served.append(app)),
    ):
        launch_edge_server(engine=FakeEngine(), library=library, out_dir=outputs, launch=launch)

    assert held == [library, outputs]
    assert (library / VOICE_ID / "voice.json").exists()
    assert not (library / ".publications" / f"{P}.json").exists()
    with TestClient(served[0], base_url=BASE_URL) as client:
        assert problems(client) == []
        assert VOICE_ID in [voice["id"] for voice in client.get("/api/voices").json()]


def test_a_save_the_studio_cannot_finish_is_shown_and_its_folder_still_reads_until_a_save_finishes_it(tmp_path):
    outputs = crashed_before("render", tmp_path, ("link", VOICE_ID, f".{P}.wav", f"{NAME}.wav"))
    library = outputs.parent / "library"
    seed_voice(library)
    (outputs / VOICE_ID / f"{NAME}.wav").write_bytes(FOREIGN)
    before = disk_state(outputs)
    record = outputs / ".publications" / f"{P}.json"

    with studio_client(tmp_path, library=library, out_dir=outputs) as client:
        (shown,) = problems(client)
        assert shown["folder"] == str(record)
        assert f"{NAME}.wav is taken by a file this publication did not write" in shown["text"]
        assert disk_state(outputs) == before
        assert client.get("/api/voices").status_code == 200
        assert len(client.get("/api/outputs", params={"voice": VOICE_ID}).json()) == 1  # The earlier take alone.

        (outputs / VOICE_ID / f"{NAME}.wav").unlink()  # Moved away by the person; the next save finishes it.
        view = run(client, "render", {"voice_id": VOICE_ID, "text": "The next take."})
        assert view["state"] == "done", view
        assert problems(client) == []
    names = sorted(artifact.sidecar_path.name for artifact in list_output_artifacts(outputs, VOICE_ID))
    assert f"{NAME}.json" in names and len(names) == 3


def test_a_folder_whose_saves_cannot_be_recovered_at_all_is_shown_and_the_library_still_reads(tmp_path):
    library = tmp_path / "voices"
    seed_voice(library)
    (tmp_path / "outputs").mkdir()
    (tmp_path / "outputs" / ".publications").write_bytes(FOREIGN)

    outputs = tmp_path / "outputs"
    app = create_edge_app(library=library, out_dir=outputs, engine=FakeEngine(), job_root=tmp_path / "jobs")
    with TestClient(app, base_url=BASE_URL) as client:
        (shown,) = problems(client)
        assert shown["folder"] == str(tmp_path / "outputs")
        assert "could not finish the saves a stop interrupted" in shown["text"]
        assert [voice["id"] for voice in client.get("/api/voices").json()] == [VOICE_ID]

        (tmp_path / "outputs" / ".publications").unlink()
        assert problems(client) == []
