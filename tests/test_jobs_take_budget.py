"""The room kept for takes holds for everything a kept job comes to hold, not only for what it brings at submit.

A preview's or a review's job later holds its takes, its record and the WAV of a publication's intent, and a
recognition's or an alignment's its result. Each is counted before it is kept: past the room, older ended jobs go
first, and otherwise a take or a result ends its job ``failed`` and an intent is refused, in plain words, before
anything of either is kept. The room an outcome is given stays its own until its record commits, so a submission
meanwhile cannot take it too. A captured file no stage will read again is removed once its stage has ended, and
counts as gone from then on.
"""

import hashlib

import numpy as np
import pytest
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import drain, runner
from spark_client_rig import wav_bytes

from voices.catalog import MAC
from voices.domain.create_contracts import TranscriptionDraft, TranscriptionSegment
from voices.domain.engine_contracts import EngineTranscript
from voices.domain.errors import JobNotFoundError, JobQueueFullError
from voices.jobs.recognition import TranscribeJob
from voices.jobs.runner import JobRunner
from voices.jobs.stages import PreviewJob
from voices.jobs.takes import FULL_AT_INTENT, FULL_AT_RESULT, FULL_AT_TAKE, JobLimits, Purpose, TakeIntent

ONE = PreviewJob(voice_ids=("test_voice",), text="One.")
CLIP = wav_bytes()
TRANSCRIBE = TranscribeJob(
    audio_name="clip.wav",
    audio_sha256="0" * 64,
    input_sha256=hashlib.sha256(CLIP).hexdigest(),
    language="English",
    model_revision=MAC.pins["asr"].revision,
)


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


def total(jobs: JobRunner) -> int:
    return sum(jobs._book.store.size(job.id) for job in jobs.jobs())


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
    assert older.id not in {job.id for job in jobs.jobs()}
    with pytest.raises(JobNotFoundError):
        jobs.stage_audio(older.id, 0)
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


def test_take_budget_race(base, monkeypatch):
    """The cold read's case: a submission made while a finished stage writes its take cannot take the same room."""
    measure = runner(base / "measure", long_takes())
    seed_voice(base / "measure" / "library", "test_voice")
    probe = measure.submit(ONE, client_key="one")
    admitted = measure._book.store.size(probe.id)
    drain(measure)
    held = measure._book.store.size(probe.id)
    limit = held + admitted // 2  # A finished preview fits, and a new one beside it only before the take is kept.
    assert 2 * admitted <= limit

    jobs = runner(base, long_takes(), limits=JobLimits(take_bytes=limit))
    finishing = jobs.submit(ONE, client_key="finishing")
    store, raced = jobs._book.store, []
    write_blob = store.write_blob

    def race_then_write(job_id: str, name: str, data: bytes) -> str:
        if not raced:
            raced.append(None)
            try:
                raced[0] = jobs.submit(ONE.model_copy(update={"text": "Late."}), client_key="late")
            except JobQueueFullError as refused:
                raced[0] = refused
        return write_blob(job_id, name, data)

    monkeypatch.setattr(store, "write_blob", race_then_write)
    jobs.step()

    assert jobs.get(finishing.id).state == "done"
    assert isinstance(raced[0], JobQueueFullError)
    assert total(jobs) <= limit


def test_a_recognition_whose_result_would_pass_the_room_ends_its_job_before_the_result_is_kept(base):
    """The cold read's case: a result with no audio grows its job's record, and that growth is bounded too."""
    words = "word " * 40_000
    engine = FakeEngine()

    def long_transcript(*, language: str, **_: object) -> EngineTranscript:
        segment = TranscriptionSegment(text=words, language=language, start=0.0, end=1.0)
        draft = TranscriptionDraft(transcript=words, language=language, duration_seconds=1.0, segments=[segment])
        return EngineTranscript(draft, engine.runtime)

    engine.handlers["recognize"] = long_transcript
    measure = runner(base / "measure", FakeEngine())
    limit = measure._book.store.size(measure.submit(TRANSCRIBE, client_key="one", attachment=CLIP).id) + 10_000
    jobs = runner(base, engine, limits=JobLimits(take_bytes=limit))
    job = jobs.submit(TRANSCRIBE, client_key="one", attachment=CLIP)
    drain(jobs)

    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state, ended.stages[0].output) == ("failed", "failed", None)
    error = ended.stages[0].error
    assert error is not None and (error.code, error.message) == ("job_queue_full", FULL_AT_RESULT)
    assert len(engine.arguments("recognize")) == 1
    assert total(jobs) <= limit
