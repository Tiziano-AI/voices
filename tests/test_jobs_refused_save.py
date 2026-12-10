"""A job's save that recovery refused fails its job with that refusal and never replaces the newer voice.

The first runner dies just after a design job's save committed. For a refusal, another writer (an older Voices,
Finder, a sync tool) then puts a newer voice at that id. Whichever code recovers the save next (a Studio start, an
unrelated save, the job's own retry), and however many starts lie between, the job fails with the refusal, the newer
voice keeps every byte, and no record is left once the job has recorded it. A save whose voice did not change
finishes.
"""

import json
from pathlib import Path

import pytest
from fakes.crashing_disk import disk_state
from fakes.engine import FakeEngine
from helpers import make_design_draft, save_voice, seed_voice
from job_scenarios import drain, runner, speaking, take

from voices.jobs.runner import JobRunner
from voices.jobs.stages import DesignJob, DesignRow
from voices.store import durable, publication

LEVEL = 0.25
REFUSED = "changed while it was being saved, so nothing was saved, and this save will not be tried again"


class Killed(BaseException):
    """The process died here; no handler of the runner sees it."""


def killed(*_args: object, **_kwargs: object) -> None:
    raise Killed


def design(voice_id: str, *, overwrite: bool) -> DesignJob:
    row = DesignRow(voice_id=voice_id, instruct="A calm narrator.", text="Hello again.", language="English")
    return DesignJob(rows=(row,), overwrite=overwrite)


def journal_states(library: Path) -> dict[str, str]:
    """Each publication record in the library's journal, by id, with its state."""
    return {path.stem: json.loads(path.read_bytes())["state"] for path in (library / ".publications").glob("*.json")}


def killed_after_commit(base: Path, voice_id: str, *, overwrite: bool) -> tuple[JobRunner, str]:
    """Seed ``test_voice``, run a design of ``voice_id`` and kill it at its first rename after its save committed
    (retiring the voice it replaces, or installing a new one); return the runner and the job's id."""
    seed_voice(base / "library")
    jobs = runner(base, speaking(LEVEL))
    job = jobs.submit(design(voice_id, overwrite=overwrite), client_key="design")
    real_rename = durable.rename

    def rename(dir_fd: int, source: str, target: str) -> None:
        if target == voice_id or target.endswith(".retired"):
            raise Killed
        real_rename(dir_fd, source, target)

    with pytest.MonkeyPatch.context() as patch, pytest.raises(Killed):
        patch.setattr(durable, "rename", rename)
        jobs.step()
    assert journal_states(base / "library") == {f"{job.id}.0": "committing"}
    return jobs, job.id


def newer_voice_saved(base: Path) -> dict[str, bytes]:
    """Move ``test_voice`` away (alive, so no inode is reused) and put a newer voice at its id, as a writer outside the
    journal would; return the newer voice's files."""
    library = base / "library"
    (library / "test_voice").rename(base / "moved-away")
    save_voice(base / "elsewhere", make_design_draft("test_voice", name="Newer", reference_text="A newer voice."))
    (base / "elsewhere" / "test_voice").rename(library / "test_voice")
    return disk_state(library / "test_voice")


def assert_refused(jobs: JobRunner, job_id: str, base: Path, newer: dict[str, bytes]) -> None:
    ended = jobs.get(job_id)
    error = ended.stages[0].error
    assert (ended.state, ended.stages[0].state) == ("failed", "failed")
    assert error is not None and error.code == "publication_conflict" and REFUSED in error.message
    assert disk_state(base / "library" / "test_voice") == newer
    assert journal_states(base / "library") == {}, "the refusal goes once its job recorded it"
    assert sorted(path.name for path in (base / "library").glob(".*")) == [".publications"]


def test_a_studio_start_refuses_the_stale_save_then_fails_its_still_publishing_job(tmp_path):
    _first, job_id = killed_after_commit(tmp_path, "test_voice", overwrite=True)
    newer = newer_voice_saved(tmp_path)

    engine = FakeEngine()
    again = runner(tmp_path, engine)  # Recovers the library first, then resumes the job that was publishing.
    assert again.problems == []
    assert_refused(again, job_id, tmp_path, newer)
    drain(again)
    assert engine.calls == []
    assert_refused(runner(tmp_path, FakeEngine()), job_id, tmp_path, newer)


def test_an_unrelated_save_refuses_the_stale_save_and_the_jobs_own_retry_replaces_nothing(tmp_path):
    jobs, job_id = killed_after_commit(tmp_path, "test_voice", overwrite=True)
    newer = newer_voice_saved(tmp_path)

    save_voice(tmp_path / "library", make_design_draft("unrelated_voice"))  # Its recovery refuses the stale save.
    assert journal_states(tmp_path / "library") == {f"{job_id}.0": "refused"}
    drain(jobs)  # The queue publishes its stage again under the same id.
    assert_refused(jobs, job_id, tmp_path, newer)
    assert (tmp_path / "library" / "unrelated_voice" / "voice.json").exists()


def test_two_starts_in_a_row_keep_the_refusal_until_the_job_records_it(tmp_path, monkeypatch):
    _first, job_id = killed_after_commit(tmp_path, "test_voice", overwrite=True)
    newer = newer_voice_saved(tmp_path)

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(publication, "publish_voice", killed)
        runner(tmp_path, FakeEngine())  # Refuses the stale save, then dies as its job publishes again.
    assert journal_states(tmp_path / "library") == {f"{job_id}.0": "refused"}
    assert disk_state(tmp_path / "library" / "test_voice") == newer

    assert_refused(runner(tmp_path, FakeEngine()), job_id, tmp_path, newer)


@pytest.mark.parametrize(
    ("voice_id", "overwrite"), [("test_voice", True), ("new_voice", False)], ids=["unchanged-overwrite", "first-save"]
)
def test_an_interrupted_save_whose_voice_did_not_change_finishes_at_the_next_start(tmp_path, voice_id, overwrite):
    _first, job_id = killed_after_commit(tmp_path, voice_id, overwrite=overwrite)

    engine = FakeEngine()
    again = runner(tmp_path, engine)
    done = again.get(job_id)
    assert (done.state, done.stages[0].state, done.stages[0].result) == ("done", "done", {"voice_id": voice_id})
    assert (tmp_path / "library" / voice_id / "reference.wav").read_bytes() == take(LEVEL)
    assert journal_states(tmp_path / "library") == {}
    assert engine.calls == []
