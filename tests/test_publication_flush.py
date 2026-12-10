"""A publication's record never says more than the disk holds durably.

The folder a publication's change lands in (the library root, or a voice's output folder) refuses to be flushed
once the publication has committed. Whoever made the change, the publication or a recovery that finds it already
made, the record stays ``committing``: the caller is told it failed and that it stays recorded, a job stays
``publishing``, and once the folder can be flushed the publication finishes, once.
"""

import errno
import json
import os
from pathlib import Path

import pytest
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import RENDER, runner
from publication_scenarios import PUBLICATION_ID, RENDER_TIMESTAMP, SCENARIOS, VOICE_ID

from voices.domain.errors import JobStoreUnwritableError
from voices.store import durable, publication, publication_render
from voices.store.output_store import list_output_artifacts
from voices.store.publication import RecoveredPublication

P = PUBLICATION_ID
SCENARIO = {scenario.name: scenario for scenario in SCENARIOS}
KIND = {"render": "render", "new_voice": "voice", "overwrite": "voice", "delete": "delete"}
EXPECTED_VIEW = {
    "render": [f"{RENDER_TIMESTAMP}__{slug}.json" for slug in ("an-earlier-take", "hello-from-the-publication-test")],
    "new_voice": ["other_voice: Original other_voice.", f"{VOICE_ID}: A brand new voice."],
    "overwrite": ["other_voice: Original other_voice.", f"{VOICE_ID}: The replacement voice."],
    "delete": ["other_voice: Original other_voice."],
}


@pytest.fixture(autouse=True)
def fixed_render_time(monkeypatch):
    monkeypatch.setattr(publication_render, "utc_now_compact", lambda: RENDER_TIMESTAMP)


def refuse(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "injected no space")


def recorded_state(root: Path, publication_id: str = P) -> str | None:
    record = root / ".publications" / f"{publication_id}.json"
    return json.loads(record.read_bytes())["state"] if record.exists() else None


class RefusedFlush:
    """Refuse every flush of ``folder`` while ``publication_id``'s record in ``root`` says it has committed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path, folder: Path, publication_id: str = P) -> None:
        self.on, self.refused = True, 0
        flush = durable.sync_directory

        def sync_directory(fd: int) -> None:
            committed = recorded_state(root, publication_id) in ("committing", "cleaning")
            if self.on and committed and folder.exists() and os.path.samestat(os.fstat(fd), folder.stat()):
                self.refused += 1
                refuse()
            flush(fd)

        monkeypatch.setattr(durable, "sync_directory", sync_directory)


def test_new_voice_not_acknowledged_on_persistently_failed_parent_flush(tmp_path, monkeypatch):
    """Ported from the cold read's review (finding 3), assertions kept."""
    case = next(case for case in SCENARIOS if case.name == "new_voice")
    case.prepare(tmp_path)
    root = case.root(tmp_path)
    sync_directory = durable.sync_directory
    refused = []

    def sync_except_installed_parent(fd):
        if os.path.samestat(os.fstat(fd), root.stat()) and (root / VOICE_ID).is_dir():
            refused.append(True)
            refuse()
        return sync_directory(fd)

    monkeypatch.setattr(durable, "sync_directory", sync_except_installed_parent)
    try:
        case.act(tmp_path, True)
    except OSError:
        pass
    assert refused, "did not reach the install's directory flush"
    state = json.loads((root / ".publications" / f"{PUBLICATION_ID}.json").read_bytes())["state"]
    assert state == "committing", "a visible but never flushed install is not a done receipt"


@pytest.mark.parametrize("name", ["render", "new_voice", "overwrite", "delete"])
def test_a_change_whose_folder_cannot_be_flushed_stays_committing_until_it_can(name, tmp_path, monkeypatch):
    scenario = SCENARIO[name]
    scenario.prepare(tmp_path)
    root = scenario.root(tmp_path)
    flush = RefusedFlush(monkeypatch, root, root / VOICE_ID if name == "render" else root)

    with pytest.raises(OSError, match="injected no space") as failed:
        scenario.act(tmp_path, True)
    assert any(f"Publication '{P}' stays recorded for recovery" in note for note in failed.value.__notes__)
    assert recorded_state(root) == "committing"

    refused = flush.refused
    with pytest.raises(OSError, match="injected no space"):  # Recovery finds the change made, and cannot flush it.
        publication.recover(root)
    assert flush.refused > refused
    assert recorded_state(root) == "committing"

    flush.on = False
    assert publication.recover(root) == [RecoveredPublication(P, KIND[name], "finished")]
    assert recorded_state(root) == "done"
    assert sorted(scenario.view(root)) == EXPECTED_VIEW[name]
    scenario.act(tmp_path, True)  # Repeating it returns the same publication.
    assert sorted(scenario.view(root)) == EXPECTED_VIEW[name]


def test_a_render_job_is_told_done_only_once_its_output_folder_is_flushed(tmp_path, monkeypatch):
    seed_voice(tmp_path / "library")
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    job = jobs.submit(RENDER, client_key="render")
    outputs = tmp_path / "outputs"
    flush = RefusedFlush(monkeypatch, outputs, outputs / "test_voice", f"{job.id}.0")

    with pytest.raises(JobStoreUnwritableError, match="cannot save its work in"):
        jobs.step()
    assert jobs.get(job.id).stages[0].state == "publishing"
    assert recorded_state(outputs, f"{job.id}.0") == "committing"

    flush.on = False
    jobs.step()
    done = jobs.get(job.id)
    assert (done.state, done.stages[0].state) == ("done", "done")
    assert len(engine.arguments("speak")) == 1
    (artifact,) = list_output_artifacts(outputs, "test_voice")
    assert done.stages[0].result is not None and done.stages[0].result["wav"] == artifact.wav_path.name
