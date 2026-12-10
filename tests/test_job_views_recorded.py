"""A finished job is shown from what its record holds, never from the files it saved.

Listing or following a job reads no library or outputs file on the event loop: a render's pair and a design's
voice are projected from the stage's recorded draft or voice and the names it published. So a sidecar moved,
replaced or unreadable since changes nothing a job reports, and a DGX Spark's ``voices design`` returns the voice
its job saved even once that id holds another voice, or none.
"""

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from helpers import make_design_draft, save_voice, seed_voice
from spark_client_rig import ServiceRig, as_spark, invoke
from studio_app import run, studio_client

from voices.spark import remote


@pytest.fixture
def unreadable():
    """Make folders unreadable for the test's span, and readable again before its files are cleaned up."""
    folders: list[Path] = []
    yield folders.append
    for folder in folders:
        folder.chmod(0o700)


@pytest.mark.parametrize("since", ["replaced", "deleted"])
def test_render_view_reads_no_sidecar(tmp_path, unreadable, since):
    """The cold read's case: a finished render's pair is the one it saved, whatever became of its sidecar."""
    seed_voice(tmp_path / "voices", "test_voice")
    request = {"kind": "render", "voice_id": "test_voice", "text": "As it was said."}
    with studio_client(tmp_path) as client:
        ended = run(client, "render", request, key="render")
        artifact = ended["stages"][0]["artifact"]
        folder = tmp_path / "outputs" / "test_voice"
        sidecar = folder / artifact["sidecar_url"].rsplit("/", 1)[-1]
        assert artifact["record"] == json.loads(sidecar.read_bytes()), "Projected as the sidecar was saved."
        if since == "replaced":
            sidecar.write_text(json.dumps({**json.loads(sidecar.read_bytes()), "text": "Something else."}))
        else:
            sidecar.unlink()
        folder.chmod(0)  # Any read of it now fails.
        unreadable(folder)
        listed = client.get("/api/jobs").json()
        followed = client.get(f"/api/jobs/{ended['id']}", params={"wait": 1, "revision": ended["revision"]}).json()

    assert artifact["record"]["text"] == "As it was said."
    assert [view["stages"][0]["artifact"] for view in listed] == [artifact]
    assert followed["stages"][0]["artifact"] == artifact


@pytest.mark.parametrize("since", ["replaced", "deleted"])
def test_spark_design_returns_the_voice_its_job_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, since: str):
    """The cold read's case: the design command no longer reads the voice back by id once its job has ended."""
    rig = ServiceRig(tmp_path)
    rig.start()
    as_spark(monkeypatch, rig)
    finished = remote.Remote._json_job

    def then_changed(self: remote.Remote, kind: str, request: Any):
        view = finished(self, kind, request)
        if since == "replaced":
            save_voice(rig.library, make_design_draft("calm", name="Another", instruct="Other."), overwrite=True)
        else:
            shutil.rmtree(rig.library / "calm")
        return view

    monkeypatch.setattr(remote.Remote, "_json_job", then_changed)
    try:
        status, doc, err = invoke("design", "--id", "calm", "--name", "Calm", "--instruct", "Calm.", "--text", "Hi.")
    finally:
        rig.stop()

    assert (status, err) == (0, ""), doc
    voice = doc["voice"]
    assert (voice["id"], voice["name"], voice["source"]["instruct"]) == ("calm", "Calm", "Calm.")
