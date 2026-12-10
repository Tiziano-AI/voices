"""The room kept for takes holds for everything a kept job comes to hold, not only for what it brings at submit.

A preview's or a review's job later holds its takes, its record and the WAV of a publication's intent, and a
recognition's or an alignment's its result. Each is counted before it is kept: past the room, older ended jobs go
first, and otherwise a take or a result ends its job ``failed`` and an intent is refused, in plain words, before
anything of either is kept. The room an outcome is given stays its own until its record commits, so a submission
meanwhile cannot take it too. A captured file no stage will read again is removed once its stage has ended, and
counts until it is gone from the disk. Each stage that has not ended holds room for its failure from its submit on,
so a failure, however long the engine's diagnostic, stays within the room; and a job whose write raised counts
until its client key settles it.
"""

import errno
import hashlib
import os

import numpy as np
import pytest
from fakes.engine import FakeEngine
from helpers import make_design_draft, save_voice, seed_voice
from job_scenarios import drain, runner
from spark_client_rig import wav_bytes

from voices.catalog import MAC
from voices.domain.create_contracts import TranscriptionDraft, TranscriptionSegment
from voices.domain.engine_contracts import EngineTranscript
from voices.domain.errors import GenerationError, JobNotFoundError, JobQueueFullError, JobStoreUnwritableError
from voices.jobs.model import FAILURE_RECORD_BYTES, STAGE_ERROR_MAX_CHARS
from voices.jobs.recognition import TranscribeJob
from voices.jobs.runner import JobRunner
from voices.jobs.stages import PreviewJob
from voices.jobs.store import JobStore
from voices.jobs.takes import (
    FULL_AT_INTENT,
    FULL_AT_RESULT,
    FULL_AT_SUBMIT,
    FULL_AT_TAKE,
    JobLimits,
    Purpose,
    TakeIntent,
)

ONE = PreviewJob(voice_ids=("test_voice",), text="One.")
TWO = ONE.model_copy(update={"text": "Two."})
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


def voice(folder, reference: np.ndarray | None = None) -> None:
    """Save ``test_voice`` in a folder's library, with ``reference`` as its reference audio when given."""
    if reference is None:
        seed_voice(folder / "library", "test_voice")
    else:
        save_voice(folder / "library", make_design_draft("test_voice"), reference)


def measured(folder, engine: FakeEngine, reference: np.ndarray | None = None) -> tuple[int, int]:
    """The bytes of a one-voice preview run alone, once submitted (its reference and record) and once finished (its
    take and record): together, with the room its failure may need, more than it ever holds at once."""
    voice(folder, reference)
    jobs = runner(folder, engine)
    job = jobs.submit(ONE, client_key="measure")
    submitted = jobs._book.store.size(job.id)
    drain(jobs)
    return submitted, jobs._book.store.size(job.id)


def fail_at_root(*_args: object) -> None:
    raise OSError(errno.EIO, "injected disk fault")


def test_take_budget_after_output(base):
    """The cold read's case: a preview admitted within the room stays within it once its take is kept."""
    submitted, finished = measured(base / "measure", FakeEngine())
    limit = submitted + finished + FAILURE_RECORD_BYTES  # Its reference and its take both, until the first is gone.
    jobs = runner(base, FakeEngine(), limits=JobLimits(take_bytes=limit))
    job = jobs.submit(ONE, client_key="one")
    drain(jobs)
    assert jobs.get(job.id).state == "done"
    assert jobs._book.store.size(job.id) <= limit
    assert kept(base, job.id) == ["job.json", "stage-0.wav"], "The captured reference went once no stage read it."


def test_a_take_that_would_pass_the_room_ends_its_job_in_plain_words_before_it_is_kept(base):
    submitted, _finished = measured(base / "measure", FakeEngine())
    engine, limit = long_takes(), submitted + FAILURE_RECORD_BYTES + 2_000
    jobs = runner(base, engine, limits=JobLimits(take_bytes=limit))
    job = jobs.submit(ONE, client_key="one")
    drain(jobs)

    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state) == ("failed", "failed")
    error = ended.stages[0].error
    assert error is not None and (error.code, error.message) == ("job_queue_full", FULL_AT_TAKE)
    assert len(engine.arguments("speak")) == 1
    assert kept(base, job.id) == ["job.json"], "Nothing of the take was kept."
    assert total(jobs) <= limit, "Its failure was recorded in the room the job held for it."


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
    submitted, finished = measured(base / "measure", FakeEngine())
    limit = submitted + finished + FAILURE_RECORD_BYTES
    jobs = runner(base, FakeEngine(), limits=JobLimits(take_bytes=limit))
    job = jobs.submit(ONE, client_key="one")
    drain(jobs)
    published: list[str] = []

    def louder(_output, audio: bytes) -> TakeIntent:
        return TakeIntent({"level": "louder"}, audio + bytes(limit))  # Another WAV than the take: kept beside it.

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
    assert jobs._book.store.size(job.id) <= limit


def test_take_budget_race(base, monkeypatch):
    """The cold read's case: a submission made while a finished stage writes its take cannot take the same room."""
    measure = runner(base / "measure", long_takes())
    seed_voice(base / "measure" / "library", "test_voice")
    probe = measure.submit(ONE, client_key="one")
    admitted = measure._book.store.size(probe.id)
    drain(measure)
    held = measure._book.store.size(probe.id)
    admitted += FAILURE_RECORD_BYTES  # What a new preview holds room for at submit: its failure too.
    limit = held + admitted  # A finished preview fits beside a new one, but not while its reference is still kept.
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
    submitted = measure._book.store.size(measure.submit(TRANSCRIBE, client_key="one", attachment=CLIP).id)
    limit = submitted + FAILURE_RECORD_BYTES + 10_000
    jobs = runner(base, engine, limits=JobLimits(take_bytes=limit))
    job = jobs.submit(TRANSCRIBE, client_key="one", attachment=CLIP)
    drain(jobs)

    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state, ended.stages[0].output) == ("failed", "failed", None)
    error = ended.stages[0].error
    assert error is not None and (error.code, error.message) == ("job_queue_full", FULL_AT_RESULT)
    assert len(engine.arguments("recognize")) == 1
    assert total(jobs) <= limit


@pytest.mark.parametrize("bound", ["slot", "bytes"])
def test_a_job_whose_write_raised_keeps_its_room_until_its_key_settles_it(base, monkeypatch, bound):
    """The cold read's case: a preview that appeared though its root flush failed still holds its slot and its bytes,
    so the next submission cannot take them too; once its key settles it, it counts as the job it is."""
    submitted, _finished = measured(base / "measure", FakeEngine())
    admission = submitted + FAILURE_RECORD_BYTES
    limits = JobLimits(open_jobs=1) if bound == "slot" else JobLimits(take_bytes=admission + admission // 2)
    refusal = "1 jobs are already waiting or running. Wait for some to finish or cancel one."
    engine = FakeEngine()
    jobs = runner(base, engine, limits=limits)
    flush = JobStore._flush_directory

    def flush_unless_root(store: JobStore, fd: int) -> None:
        if os.path.samestat(os.fstat(fd), store.root.stat()):
            fail_at_root()
        flush(store, fd)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_flush_directory", flush_unless_root)
        with pytest.raises(JobStoreUnwritableError):
            jobs.submit(ONE, client_key="one")
    (appeared,) = [path.name for path in (base / "jobs").iterdir()]

    with pytest.raises(JobQueueFullError) as refused:
        jobs.submit(TWO, client_key="two")
    assert str(refused.value) == (refusal if bound == "slot" else FULL_AT_SUBMIT)
    assert jobs.submit(ONE, client_key="one").id == appeared, "Its key settles it: the job that appeared."
    with pytest.raises(JobQueueFullError):
        jobs.submit(TWO, client_key="two")
    drain(jobs)
    jobs.submit(TWO, client_key="two")
    drain(jobs)
    assert len(engine.arguments("speak")) == 2
    assert total(jobs) <= limits.take_bytes


def test_a_job_whose_write_raised_and_never_appeared_frees_its_room_once_its_key_settles_it(base, monkeypatch):
    jobs = runner(base, FakeEngine(), limits=JobLimits(open_jobs=1))
    with monkeypatch.context() as patch:
        patch.setattr("voices.store.durable.rename", fail_at_root)
        with pytest.raises(JobStoreUnwritableError):
            jobs.submit(ONE, client_key="one")
    assert list((base / "jobs").iterdir()) == []
    with pytest.raises(JobQueueFullError):
        jobs.submit(TWO, client_key="two")  # Its key has not yet settled whether the first appeared.
    assert jobs.keyed("one") is None
    jobs.submit(TWO, client_key="two")


def test_a_reference_its_removal_left_on_the_disk_was_counted_with_the_take_all_along(base, monkeypatch):
    """The cold read's case: a stage's captured reference is removed only after its take is recorded, and that removal
    may fail; the room never counts it gone before it is, so the disk stays within the room either way."""
    reference = np.zeros(24_000, dtype=np.float32)  # Larger than the room a failure holds, so counting it shows.
    submitted, finished = measured(base / "measure", long_takes(), reference)
    remove_blob = JobStore.remove_blob

    def keep_references(store: JobStore, job_id: str, name: str, *, flush: bool = True) -> None:
        if name.startswith("ref-"):
            raise OSError(errno.EIO, "injected disk fault")
        remove_blob(store, job_id, name, flush=flush)

    monkeypatch.setattr(JobStore, "remove_blob", keep_references)
    limit = finished + FAILURE_RECORD_BYTES + 2_000  # The finished preview fits; not its reference beside its take.
    jobs = runner(base / "tight", long_takes(), limits=JobLimits(take_bytes=limit))
    voice(base / "tight", reference)
    job = jobs.submit(ONE, client_key="one")
    drain(jobs)
    error = jobs.get(job.id).stages[0].error
    assert error is not None and error.message == FULL_AT_TAKE
    assert total(jobs) <= limit

    roomy = submitted + finished + FAILURE_RECORD_BYTES
    again = runner(base / "roomy", long_takes(), limits=JobLimits(take_bytes=roomy))
    voice(base / "roomy", reference)
    kept_job = again.submit(ONE, client_key="one")
    drain(again)
    assert again.get(kept_job.id).state == "done"
    assert any(name.startswith("ref-") for name in kept(base / "roomy", kept_job.id)), "Its removal failed."
    assert total(again) <= roomy


def test_a_failure_however_long_its_diagnostic_stays_within_the_room(base):
    """The cold read's case: an engine's huge diagnostic, with no disk fault, is cut short and recorded in the room its
    job held for its failure from its submit on, which no other submission can take meanwhile."""
    submitted, _finished = measured(base / "measure", FakeEngine())
    limit = submitted + FAILURE_RECORD_BYTES

    def fail(**_: object) -> None:
        raise GenerationError("\x01" * 4_000_000)  # Each character is six bytes once escaped in the record.

    jobs = runner(base, FakeEngine(speak=fail), limits=JobLimits(take_bytes=limit))
    job = jobs.submit(ONE, client_key="one")
    with pytest.raises(JobQueueFullError, match=FULL_AT_SUBMIT):
        jobs.submit(TWO, client_key="two")  # Its bytes would fit beside the first job, but not with its failure's.
    drain(jobs)
    error = jobs.get(job.id).stages[0].error
    assert error is not None and error.code == "generation"
    assert len(error.message) == STAGE_ERROR_MAX_CHARS and error.message.endswith("\u2026")
    assert total(jobs) <= limit
