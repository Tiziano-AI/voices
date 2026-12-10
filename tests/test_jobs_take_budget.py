"""The room kept for takes holds for everything a kept job comes to hold, not only for what it brings at submit.

A preview's or a review's job later holds its takes, its record and the WAV of a publication's intent. Each is
counted before it is kept: past the room, older ended jobs go first, and otherwise a take ends its job ``failed`` and
an intent is refused, in plain words, before anything of either is kept. A captured file no stage will read again is
removed once its stage has ended, and counts as gone from then on.
"""

import numpy as np
import pytest
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import drain, runner

from voices.domain.errors import JobNotFoundError, JobQueueFullError
from voices.jobs.stages import PreviewJob
from voices.jobs.takes import FULL_AT_INTENT, FULL_AT_TAKE, JobLimits, Purpose, TakeIntent

ONE = PreviewJob(voice_ids=("test_voice",), text="One.")


@pytest.fixture
def base(tmp_path):
    seed_voice(tmp_path / "library", "test_voice")
    return tmp_path


def long_takes(seconds: float = 2.0) -> FakeEngine:
    """An engine whose takes are far larger than the reference a preview captures."""
    engine = FakeEngine()
    engine.handlers["speak"] = lambda **_: engine.audio(np.zeros(int(24_000 * seconds), dtype=np.float32))
    return engine


def kept(base, job_id: str) -> list[str]:
    return sorted(path.name for path in (base / "jobs" / job_id).iterdir())


def test_take_budget_after_output(base):
    """The cold read's case: a preview admitted within the room stays within it once its take is kept."""
    limit = 12_000
    jobs = runner(base, FakeEngine(), limits=JobLimits(take_bytes=limit))
    job = jobs.submit(ONE, client_key="one")
    drain(jobs)
    assert jobs.get(job.id).state == "done"
    assert jobs._book.store.size(job.id) <= limit
    assert kept(base, job.id) == ["job.json", "stage-0.wav"], "The captured reference went once no stage read it."


def test_a_take_that_would_pass_the_room_ends_its_job_in_plain_words_before_it_is_kept(base):
    measure = runner(base / "measure", FakeEngine())
    seed_voice(base / "measure" / "library", "test_voice")
    submitted = measure._book.store.size(measure.submit(ONE, client_key="one").id)

    engine = long_takes()
    jobs = runner(base, engine, limits=JobLimits(take_bytes=submitted + 2_000))
    job = jobs.submit(ONE, client_key="one")
    drain(jobs)

    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state) == ("failed", "failed")
    error = ended.stages[0].error
    assert error is not None and (error.code, error.message) == ("job_queue_full", FULL_AT_TAKE)
    assert len(engine.arguments("speak")) == 1
    assert kept(base, job.id) == ["job.json"], "Nothing of the take was kept."


def test_a_take_makes_room_by_removing_an_older_ended_job_never_its_own(base):
    first = runner(base, long_takes(), limits=JobLimits())
    older = first.submit(ONE, client_key="older")
    drain(first)
    held = first._book.store.size(older.id)

    jobs = runner(base, long_takes(), limits=JobLimits(take_bytes=2 * held - 1))
    newer = jobs.submit(ONE.model_copy(update={"text": "Two."}), client_key="newer")
    assert jobs.get(older.id).state == "done", "Admitted beside the older job: its take is not kept yet."
    drain(jobs)

    assert jobs.get(newer.id).state == "done"
    with pytest.raises(JobNotFoundError):
        jobs.get(older.id)
    assert jobs._book.store.size(newer.id) <= 2 * held - 1


def test_saving_a_take_that_would_pass_the_room_is_refused_before_anything_is_kept(base):
    measure = runner(base / "measure", FakeEngine())
    seed_voice(base / "measure" / "library", "test_voice")
    done = measure.submit(ONE, client_key="one")
    drain(measure)
    size = measure._book.store.size(done.id)

    jobs = runner(base, FakeEngine(), limits=JobLimits(take_bytes=size + 4_000))
    job = jobs.submit(ONE, client_key="one")
    drain(jobs)
    published: list[str] = []

    def louder(_output, audio: bytes) -> TakeIntent:
        return TakeIntent({"level": "louder"}, audio + bytes(8_000))  # Another WAV than the take: kept beside it.

    def publish(_intent: TakeIntent, publication_id: str):
        published.append(publication_id)
        return {"published": publication_id}

    export = Purpose("export", base / "outputs", louder, publish, "Spent.")
    with pytest.raises(JobQueueFullError) as refused:
        jobs.takes.publish(job.id, 0, "asked", export)
    assert str(refused.value) == FULL_AT_INTENT
    assert published == []
    assert kept(base, job.id) == ["job.json", "stage-0.wav"]
    assert jobs.get(job.id).stages[0].result is None

    same = Purpose("export", base / "outputs", lambda _output, audio: TakeIntent({}, audio), publish, "Spent.")
    assert jobs.takes.publish(job.id, 0, "asked again", same) == {
        "published": f"{job.publication_id(0)}.export",
        "request_sha256": "asked again",
    }, "An intent that reuses the take itself adds only its record, which fits."
    assert jobs._book.store.size(job.id) <= size + 4_000
