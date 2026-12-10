"""Submitting is idempotent by client key: a retried submit returns the job it made and never queues a second."""

import shutil
import threading
from concurrent.futures import ThreadPoolExecutor, wait

import pytest
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import PREVIEW, RENDER, drain, runner

from voices.domain.errors import InvalidInputError, JobKeyConflictError, JobRecordError
from voices.domain.speech_contracts import SpeechReferenceIdentity
from voices.jobs import runner as runner_module
from voices.jobs.stages import PreviewJob, RenderJob, request_digest


@pytest.fixture
def library(tmp_path):
    seed_voice(tmp_path / "library", "test_voice")
    seed_voice(tmp_path / "library", "second_voice")
    return tmp_path / "library"


def test_the_same_key_and_request_return_the_job_already_made_and_it_runs_once(tmp_path, library):
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    first = jobs.submit(RENDER, client_key="studio:render-1")
    assert jobs.submit(RenderJob(voice_id="test_voice", text=RENDER.text), client_key="studio:render-1") == first
    drain(jobs)
    done = jobs.get(first.id)
    assert jobs.submit(RENDER, client_key="studio:render-1") == done  # After it ended, too.
    drain(jobs)
    assert [job.id for job in jobs.jobs()] == [first.id]
    assert len(engine.calls) == 1


def test_a_key_whose_job_record_cannot_be_read_submits_nothing_until_that_folder_is_gone(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())
    damaged = jobs.submit(RENDER, client_key="render-1")
    other = jobs.submit(PREVIEW, client_key="preview-1")
    folder = tmp_path / "jobs" / damaged.id
    (folder / "job.json").write_bytes(b"{not json")

    again = runner(tmp_path, FakeEngine())
    with pytest.raises(JobRecordError, match="Look at that folder, then remove it.") as refused:
        again.submit(RENDER, client_key="render-1")
    assert str(folder) in str(refused.value)
    assert [job.id for job in again.jobs()] == [other.id]
    assert sorted(path.name for path in (tmp_path / "jobs").iterdir()) == sorted((damaged.id, other.id))

    shutil.rmtree(folder)
    anew = again.submit(RENDER, client_key="render-1")
    assert anew.id != damaged.id
    assert runner(tmp_path, FakeEngine()).problems == [], "No duplicate key is left for the next load."


def test_the_same_key_with_another_request_is_refused_and_queues_nothing(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())
    first = jobs.submit(RENDER, client_key="render-1")
    with pytest.raises(JobKeyConflictError, match="render-1"):
        jobs.submit(RenderJob(voice_id="test_voice", text="Another line."), client_key="render-1")
    assert [job.id for job in jobs.jobs()] == [first.id]
    assert [path.name for path in (tmp_path / "jobs").iterdir()] == [first.id]


def test_a_retried_submit_after_a_restart_finds_the_job_it_made(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())
    first = jobs.submit(PREVIEW, client_key="compare-1")
    engine = FakeEngine()
    again = runner(tmp_path, engine)
    assert again.submit(PREVIEW, client_key="compare-1").id == first.id
    drain(again)
    assert len(engine.calls) == 2
    assert [job.id for job in again.jobs()] == [first.id]


def test_concurrent_submits_with_one_key_make_one_job(tmp_path, library):
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    start = threading.Barrier(8)
    made: list[str] = []

    def submit() -> None:
        start.wait()
        made.append(jobs.submit(RENDER, client_key="double-click").id)

    threads = [threading.Thread(target=submit) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert len(made) == 8
    assert len(set(made)) == 1
    drain(jobs)
    assert len(engine.calls) == 1


def test_different_keys_make_different_jobs_even_for_the_same_request(tmp_path, library):
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    one = jobs.submit(RENDER, client_key="take-1")
    two = jobs.submit(RENDER, client_key="take-2")
    assert one.id != two.id
    assert (one.sequence, two.sequence) == (1, 2)
    drain(jobs)
    assert len(engine.calls) == 2


@pytest.mark.parametrize("key", ["", "-leading-dash", "has space", "x" * 129, "slash/inside"])
def test_a_malformed_client_key_is_refused_before_anything_is_captured(tmp_path, library, key):
    jobs = runner(tmp_path, FakeEngine())
    with pytest.raises(InvalidInputError, match="client key"):
        jobs.submit(RENDER, client_key=key)
    assert jobs.jobs() == []


def test_a_request_is_recognized_by_its_content_whatever_order_its_maps_were_built_in(tmp_path):
    reference = SpeechReferenceIdentity(reference_sha256="a" * 64, reference_text_sha256="b" * 64)
    other = SpeechReferenceIdentity(reference_sha256="c" * 64, reference_text_sha256="d" * 64)
    voices = ("test_voice", "second_voice")
    one = PreviewJob(voice_ids=voices, text="Hi.", expected_references={"test_voice": reference, "second_voice": other})
    two = PreviewJob(voice_ids=voices, text="Hi.", expected_references={"second_voice": other, "test_voice": reference})
    assert request_digest(one) == request_digest(two)
    assert request_digest(one) != request_digest(one.model_copy(update={"text": "Hello."}))
    assert request_digest(one) != request_digest(one.model_copy(update={"voice_ids": voices[::-1]}))


def test_a_key_is_looked_up_without_making_a_job(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())
    assert jobs.keyed("render-1") is None
    made = jobs.submit(RENDER, client_key="render-1")
    assert jobs.keyed("render-1") == made
    assert [job.id for job in jobs.jobs()] == [made.id]
    with pytest.raises(InvalidInputError, match="client key"):
        jobs.keyed("has space")


def test_a_key_whose_job_record_cannot_be_read_is_not_looked_up_as_no_job(tmp_path, library):
    """A lookup that said 'no job' here would let its caller believe the request never landed."""
    damaged = runner(tmp_path, FakeEngine()).submit(RENDER, client_key="render-1")
    (tmp_path / "jobs" / damaged.id / "job.json").write_bytes(b"{not json")

    with pytest.raises(JobRecordError, match="Look at that folder, then remove it."):
        runner(tmp_path, FakeEngine()).keyed("render-1")


def test_a_submit_whose_caller_has_gone_makes_no_job(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())
    with pytest.raises(InvalidInputError, match="Nothing was queued"):
        jobs.submit(RENDER, client_key="render-1", waiting=lambda: False)
    assert jobs.keyed("render-1") is None
    assert list((tmp_path / "jobs").iterdir()) == []
    kept = jobs.submit(RENDER, client_key="render-1", waiting=lambda: True)  # A retry of the key still lands.
    assert jobs.keyed("render-1") == kept


def test_a_lookup_during_a_submit_waits_for_it_and_finds_its_job(tmp_path, library, monkeypatch):
    """The lookup takes the key's turn, so it never answers 'no job' while a submit of that key is making one."""
    jobs = runner(tmp_path, FakeEngine())
    capturing, release = threading.Event(), threading.Event()
    real_capture = runner_module.capture

    def held_capture(*arguments):
        capturing.set()
        assert release.wait(10)
        return real_capture(*arguments)

    monkeypatch.setattr(runner_module, "capture", held_capture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        submitted = pool.submit(jobs.submit, RENDER, client_key="render-1", waiting=lambda: True)
        assert capturing.wait(10)
        looked_up = pool.submit(jobs.keyed, "render-1")
        assert not wait([looked_up], timeout=0.3).done  # Held behind the submit's turn, not answered "no job".
        release.set()
        assert looked_up.result(10) == submitted.result(10)
