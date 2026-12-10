"""One request, at most one engine call and one output, whatever the disk does.

A submission whose write raised may still have made its job: its key's next submission finds that job before making
another, in this process or after a restart, and two records of one key found at start never both run. An engine
call's outcome, a take or a failure, is kept until its record commits, so a write the disk refuses is retried and the
engine is not. A start that finds a stage running counts that interruption; the second fails the job rather than run
its engine call a third time.
"""

import errno
import json
import os
import shutil
from datetime import timedelta

import pytest
from fakes.clock import FakeClock
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import DESIGN, RENDER, drain, runner, speaking, take

from voices.domain.errors import GenerationError, JobStoreUnwritableError
from voices.jobs.model import INTERRUPTED_TWICE
from voices.jobs.store import JobStore, key_mark
from voices.store.output_store import list_output_artifacts


class Killed(BaseException):
    """The process died here; no handler of the runner sees it."""


def refuse(*_args: object, **_kwargs: object) -> None:
    raise OSError(errno.ENOSPC, "injected no space")


def renders(base) -> int:
    return len(list_output_artifacts(base / "outputs", "test_voice"))


def folders(base) -> list[str]:
    return sorted(path.name for path in (base / "jobs").iterdir())


@pytest.fixture
def base(tmp_path):
    seed_voice(tmp_path / "library", "test_voice")
    return tmp_path


def test_one_key_after_root_flush_failure(base, monkeypatch):
    """The cold read's case: the job appeared though its root flush failed; the retry and a restart find it."""
    engine = FakeEngine()
    jobs = runner(base, engine)
    store = jobs._book.store
    flush = store._flush_directory
    with monkeypatch.context() as patch:

        def flush_unless_root(fd):
            if os.path.samestat(os.fstat(fd), store.root.stat()):
                refuse()
            flush(fd)

        patch.setattr(store, "_flush_directory", flush_unless_root)
        with pytest.raises(JobStoreUnwritableError):
            jobs.submit(RENDER, client_key="one")
    jobs.submit(RENDER, client_key="one")
    restarted = runner(base, engine)
    drain(restarted)
    observed = (len(restarted.jobs()), len(engine.arguments("speak")), renders(base))
    assert observed == (1, 1, 1)


def test_a_retry_in_the_same_process_gets_the_job_that_appeared_and_it_runs_once(base, monkeypatch):
    engine = FakeEngine()
    jobs = runner(base, engine)
    flush = JobStore._flush_directory

    def flush_unless_root(store: JobStore, fd: int) -> None:
        if os.path.samestat(os.fstat(fd), store.root.stat()):
            refuse()
        flush(store, fd)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_flush_directory", flush_unless_root)
        with pytest.raises(JobStoreUnwritableError):
            jobs.submit(RENDER, client_key="one")
    (appeared,) = folders(base)  # Its folder was renamed into place; only the flush that makes that durable failed.
    assert jobs.jobs() == [], "Unsure, it is not shown until its key settles it."

    again = jobs.submit(RENDER, client_key="one")
    assert again.id == appeared
    assert jobs.submit(RENDER, client_key="one").id == appeared
    drain(jobs)
    assert (folders(base), len(engine.arguments("speak")), renders(base)) == ([appeared], 1, 1)


def test_a_submission_that_never_appeared_is_made_anew_once(base, monkeypatch):
    engine = FakeEngine()
    jobs = runner(base, engine)
    with monkeypatch.context() as patch:
        patch.setattr("voices.store.durable.rename", refuse)
        with pytest.raises(JobStoreUnwritableError):
            jobs.submit(RENDER, client_key="one")
    assert folders(base) == []

    made = jobs.submit(RENDER, client_key="one")
    drain(jobs)
    assert (folders(base), len(engine.arguments("speak")), renders(base)) == ([made.id], 1, 1)


def second_copy(base, job_id: str, client_key: str, **changes: object) -> str:
    """Copy a kept job under another id of the same key, as a disk restored from two backups might hold it."""
    other = key_mark(client_key) + "f" * 16
    shutil.copytree(base / "jobs" / job_id, base / "jobs" / other)
    record = json.loads((base / "jobs" / other / "job.json").read_bytes())
    record.update(id=other, **changes)
    (base / "jobs" / other / "job.json").write_text(json.dumps(record))
    return other


def test_two_records_of_one_key_found_at_start_run_once_and_the_other_is_reported(base):
    first = runner(base, FakeEngine()).submit(RENDER, client_key="one")
    copy = second_copy(base, first.id, "one", sequence=first.sequence + 1)

    engine = FakeEngine()
    again = runner(base, engine)
    assert [job.id for job in again.jobs()] == [first.id]
    (problem,) = again.problems
    aside = base / "jobs" / f".copy-{copy}"
    assert problem.folder == aside
    assert problem.text == (
        f"The job kept in {aside} is a second copy of the job in {base / 'jobs' / first.id}, so "
        "Voices set it aside and never runs it. Remove that folder. Other work carries on."
    )
    assert again.submit(RENDER, client_key="one").id == first.id
    drain(again)
    assert (len(engine.arguments("speak")), renders(base)) == (1, 1)

    shutil.rmtree(aside)
    assert again.problems == []


def test_of_two_records_of_one_key_the_one_that_ran_is_kept_and_nothing_runs_again(base):
    jobs = runner(base, FakeEngine())
    done = jobs.submit(RENDER, client_key="one")
    drain(jobs)
    stage = json.loads((base / "jobs" / done.id / "job.json").read_bytes())["stages"][0]
    unrun = {**stage, "state": "pending", "output": None, "output_sha256": None, "result": None}
    waiting = second_copy(base, done.id, "one", sequence=done.sequence - 1, state="queued", stages=[unrun])

    engine = FakeEngine()
    again = runner(base, engine)
    assert [(job.id, job.state) for job in again.jobs()] == [(done.id, "done")]
    assert [problem.folder.name for problem in again.problems] == [f".copy-{waiting}"]
    drain(again)
    assert engine.calls == [] and renders(base) == 1


def test_a_second_copy_never_runs_once_the_job_that_ran_for_its_key_is_purged(base):
    """The cold read's case: the copy is set aside on disk at the first start, so no later start runs it."""
    first = runner(base, FakeEngine()).submit(RENDER, client_key="one")
    copy = second_copy(base, first.id, "one", sequence=first.sequence + 1)
    engine, clock = FakeEngine(), FakeClock()
    drain(runner(base, engine, clock=clock))
    clock.advance(timedelta(hours=25).total_seconds())

    purged = runner(base, engine, clock=clock)  # Its start purges the job that ran.
    assert purged.jobs() == []
    restarted = runner(base, engine, clock=clock)
    drain(restarted)

    assert (len(engine.arguments("speak")), renders(base), restarted.jobs()) == (1, 1, [])
    assert [problem.folder.name for problem in restarted.problems] == [f".copy-{copy}"]


def test_failed_engine_outcome_survives_write_stall(base, monkeypatch):
    """The cold read's case: a failure the disk would not record is recorded later, without a second call."""

    def fail(**_):
        raise GenerationError("first and only outcome")

    engine = FakeEngine(speak=fail)
    jobs = runner(base, engine)
    job = jobs.submit(RENDER, client_key="one")
    store = jobs._book.store
    save = store.save
    with monkeypatch.context() as patch:

        def save_unless_failed(job):
            if job.state == "failed":
                refuse()
            return save(job)

        patch.setattr(store, "save", save_unless_failed)
        with pytest.raises(JobStoreUnwritableError):
            jobs.step()
    drain(jobs)
    assert jobs.get(job.id).state == "failed"
    assert jobs.get(job.id).stages[0].error.message == "first and only outcome"  # pyright: ignore[reportOptionalMemberAccess]
    assert len(engine.arguments("speak")) == 1


def killed_during(operation: str) -> FakeEngine:
    def die(**_: object):
        raise Killed

    return FakeEngine(**{operation: die})


def test_a_job_whose_engine_call_a_stop_cut_short_runs_again_and_counts_it(base):
    jobs = runner(base, killed_during("speak"))
    job = jobs.submit(RENDER, client_key="one")
    with pytest.raises(Killed):
        jobs.step()

    engine = speaking(0.5)
    again = runner(base, engine)
    resumed = again.get(job.id)
    assert (resumed.state, resumed.interruptions, resumed.stages[0].state) == ("queued", 1, "pending")
    drain(again)
    assert (again.get(job.id).state, len(engine.calls), renders(base)) == ("done", 1, 1)
    assert json.loads((base / "jobs" / job.id / "job.json").read_bytes())["interruptions"] == 1


def test_a_job_cut_short_twice_fails_in_plain_words_and_is_not_run_a_third_time(base):
    jobs = runner(base, killed_during("speak"))
    job = jobs.submit(RENDER, client_key="one")
    with pytest.raises(Killed):
        jobs.step()
    second = runner(base, killed_during("speak"))
    with pytest.raises(Killed):
        second.step()

    engine = FakeEngine()
    third = runner(base, engine)
    ended = third.get(job.id)
    assert (ended.state, ended.interruptions, ended.stages[0].state) == ("failed", 2, "failed")
    assert ended.stages[0].error == INTERRUPTED_TWICE
    assert INTERRUPTED_TWICE.message == (
        "Voices stopped twice while this job was running, so it did not run it a third time. "
        "Submit it again to try once more."
    )
    drain(third)
    assert engine.calls == [] and renders(base) == 0


def test_a_take_written_before_a_stop_is_discarded_and_its_stage_runs_again(base, monkeypatch):
    jobs = runner(base, speaking(0.25))
    job = jobs.submit(RENDER, client_key="one")
    save = JobStore.save

    def die_before_recording_the_take(store: JobStore, recorded) -> None:
        if recorded.state == "publishing":
            raise Killed
        save(store, recorded)

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(JobStore, "save", die_before_recording_the_take)
        jobs.step()
    assert (base / "jobs" / job.id / "stage-0.wav").exists()

    engine = speaking(0.75)
    again = runner(base, engine)
    assert not (base / "jobs" / job.id / "stage-0.wav").exists(), "The staged take is discarded at start."
    drain(again)
    (artifact,) = list_output_artifacts(base / "outputs", "test_voice")
    assert artifact.wav_path.read_bytes() == take(0.75)
    assert (len(engine.calls), again.get(job.id).interruptions) == (1, 1)


def test_a_publication_cut_short_is_finished_at_start_and_not_counted_as_an_interruption(base, monkeypatch):
    jobs = runner(base, speaking(0.25))
    job = jobs.submit(DESIGN, client_key="pack")

    def die(*_args: object) -> None:
        raise Killed

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr("voices.jobs.stage_runner.StageRunner.publish", die)
        jobs.step()
    assert jobs.get(job.id).stages[0].state == "publishing"

    engine = speaking(0.75)
    again = runner(base, engine)
    resumed = again.get(job.id)
    assert ([stage.state for stage in resumed.stages], resumed.interruptions) == (["done", "pending"], 0)
    drain(again)
    assert again.get(job.id).state == "done"
    assert len(engine.arguments("design")) == 1, "Only the second voice is designed; the first was published."
