"""A job is told how its publication ended only once the publication's own record settles it.

A stage's publication that committed, or whose record cannot say, is never recorded failed: the stage stays
``publishing`` and the queue waits (``stall``) until it can be finished, then records it done, once. A publication that
finished before its answer was lost is recorded done from its receipt. Only one that published nothing fails its job.
"""

import json
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from fakes.clock import FakeClock
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import RENDER, drain, runner, speaking, take

from voices.domain.errors import JobRecordError, JobStoreUnwritableError, PublicationRecoveryError
from voices.jobs.kind import StageContext
from voices.jobs.runner import JobRunner
from voices.jobs.store import JobStore
from voices.store import durable, publication, publication_render
from voices.store.output_store import list_output_artifacts

FOREIGN = b"saved by another writer"
LEVEL = 0.25


class Killed(BaseException):
    """The process died inside a publication; no handler of the runner sees it."""


def killed(*_args: object, **_kwargs: object) -> None:
    raise Killed


def until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


def refuse(*_args, **_kwargs):
    raise OSError(28, "injected no space")


def journal_names(root: Path) -> list[str]:
    journal = root / ".publications"
    return sorted(path.name for path in journal.iterdir() if path.name != ".lock") if journal.exists() else []


def test_transient_output_disk_failure_keeps_publication_pending(tmp_path, monkeypatch):
    """Ported from the cold read's review (finding 7), assertions kept."""
    seed_voice(tmp_path / "library")
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    job = jobs.submit(RENDER, client_key="one")
    link = durable.link
    with monkeypatch.context() as patch:

        def link_except_output(fd, src, dst):
            if dst.endswith(".wav"):
                refuse()
            return link(fd, src, dst)

        patch.setattr(durable, "link", link_except_output)
        try:
            jobs.step()
        except JobStoreUnwritableError, OSError:
            pass
    restarted = runner(tmp_path, engine)
    publication.recover(tmp_path / "outputs")
    drain(restarted)
    observed = (
        restarted.get(job.id).state,
        len(engine.arguments("speak")),
        len(list_output_artifacts(tmp_path / "outputs", "test_voice")),
    )
    assert observed == ("done", 1, 1)


def test_a_render_whose_name_was_taken_after_it_committed_waits_publishing_then_publishes_once(tmp_path, monkeypatch):
    seed_voice(tmp_path / "library")
    begin, taken = publication_render.begin, []

    def committed_then_another_writer_takes_its_name(journal, directory_fd, *args, **kwargs):
        entry = begin(journal, directory_fd, *args, **kwargs)
        if not taken:
            taken.append(tmp_path / "outputs" / entry.voice_id / entry.wav)
            taken[0].write_bytes(FOREIGN)
        return entry

    monkeypatch.setattr(publication_render, "begin", committed_then_another_writer_takes_its_name)
    engine = FakeEngine()
    context = StageContext(engine, tmp_path / "library", tmp_path / "outputs")
    jobs = JobRunner(JobStore(tmp_path / "jobs"), context, None, FakeClock(), retry=0.01)
    job = jobs.submit(RENDER, client_key="render")
    jobs.start()
    try:
        until(lambda: jobs.stall is not None)
        stall = jobs.stall
        assert stall is not None
        assert stall.text.startswith(
            f"The queue is paused because a save it began in {tmp_path / 'outputs'} cannot be finished yet."
        )
        assert f"{taken[0].name} is taken by a file this publication did not write" in stall.text
        assert "That job keeps waiting rather than failing" in stall.text
        held = jobs.get(job.id)
        assert (held.state, held.stages[0].state, held.stages[0].error) == ("publishing", "publishing", None)
        assert list_output_artifacts(tmp_path / "outputs", "test_voice") == []

        taken[0].unlink()  # The person moves the other file away; the queue carries on by itself.
        done = jobs.wait(job.id, 10)
        until(lambda: jobs.stall is None)
    finally:
        jobs.close()

    assert (done.state, done.stages[0].state) == ("done", "done")
    assert len(engine.arguments("speak")) == 1
    (artifact,) = list_output_artifacts(tmp_path / "outputs", "test_voice")
    assert done.stages[0].result is not None and done.stages[0].result["wav"] == artifact.wav_path.name
    assert journal_names(tmp_path / "outputs") == []


@pytest.mark.parametrize(
    "lost",
    [RuntimeError("the answer was lost"), JobRecordError("the answer was lost"), PublicationRecoveryError("lost")],
    ids=["unexpected", "record", "recovery"],
)
def test_a_publication_that_finished_before_its_answer_was_lost_is_recorded_done_from_its_receipt(
    lost, tmp_path, monkeypatch
):
    seed_voice(tmp_path / "library")
    publish_render = publication.publish_render

    def published_then_lost(*args, **kwargs):
        publish_render(*args, **kwargs)
        raise lost

    monkeypatch.setattr(publication, "publish_render", published_then_lost)
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    job = jobs.submit(RENDER, client_key="render")
    drain(jobs)

    done = jobs.get(job.id)
    assert (done.state, done.stages[0].state, done.stages[0].error) == ("done", "done", None)
    (artifact,) = list_output_artifacts(tmp_path / "outputs", "test_voice")
    assert done.stages[0].result == {
        "voice_id": "test_voice",
        "wav": artifact.wav_path.name,
        "sidecar": artifact.sidecar_path.name,
    }
    assert len(engine.arguments("speak")) == 1
    assert journal_names(tmp_path / "outputs") == []  # Its receipt is forgotten once the result is recorded.


def test_a_take_damaged_after_its_publication_committed_is_recorded_done_not_failed(tmp_path, monkeypatch):
    seed_voice(tmp_path / "library")
    jobs = runner(tmp_path, speaking(LEVEL))
    job = jobs.submit(RENDER, client_key="render")
    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(publication_render, "finish", killed)
        jobs.step()
    (record,) = (tmp_path / "outputs" / ".publications").glob("*.json")
    assert json.loads(record.read_bytes())["state"] == "committing"
    (tmp_path / "jobs" / job.id / "stage-0.wav").write_bytes(b"not the take it recorded")

    engine = FakeEngine()
    again = runner(tmp_path, engine)  # Its start finishes the publication; the job reads the receipt.
    drain(again)
    done = again.get(job.id)
    assert (done.state, done.stages[0].state, done.stages[0].error) == ("done", "done", None)
    (artifact,) = list_output_artifacts(tmp_path / "outputs", "test_voice")
    assert artifact.wav_path.read_bytes() == take(LEVEL)
    assert engine.calls == []
