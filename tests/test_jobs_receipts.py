"""A key's receipt keeps a key that already ran from running again, for as long as its caller may retry it.

A start counts one record per client key, its job folders and its receipt together: a receipt that shows the key's
job ended counts over a folder of that key still waiting, which is set aside before anything runs. No receipt is
dropped before its time to make room for another: at the bound on receipts new work is refused instead. And no
receipt is ever written that a start could not read back: a request, a result or a record too large for one is
refused before anything of it is kept, and a job kept from before that bound stays until its time is up.
"""

import hashlib
import json
import shutil
from datetime import timedelta

import pytest
from fakes.clock import FakeClock
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import PREVIEW, drain, runner
from spark_client_rig import wav_bytes

from voices.catalog import MAC
from voices.domain.create_contracts import TranscriptionDraft, TranscriptionSegment
from voices.domain.engine_contracts import EngineTranscript
from voices.domain.errors import InvalidInputError, JobQueueFullError, JobRecordError
from voices.jobs.receipts import MAX_RECEIPT_BYTES, Receipts, compacted, receipt_bytes
from voices.jobs.recognition import TranscribeJob
from voices.jobs.store import key_mark
from voices.jobs.takes import FULL_AT_SUBMIT, RECEIPTS_HELD, TOO_LARGE_TO_KEEP, JobLimits

ONE_TAKE = JobLimits(takes=1)
SECOND = PREVIEW.model_copy(update={"text": "Second."})
THIRD = PREVIEW.model_copy(update={"text": "Third."})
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
    seed_voice(tmp_path / "library", "second_voice")
    return tmp_path


def receipts(base) -> list[str]:
    return sorted(path.name for path in (base / "jobs").iterdir() if path.name.startswith(".receipt-"))


def test_a_waiting_folder_of_a_key_whose_receipt_shows_it_ended_is_set_aside_and_never_runs(base):
    """The cold read's case: a key's completed receipt counts over a folder of that key still waiting, at every
    start, so its request never runs a second time."""
    engine = FakeEngine()
    jobs = runner(base, engine, limits=ONE_TAKE)
    first = jobs.submit(PREVIEW, client_key="first")
    shutil.copytree(base / "jobs" / first.id, base / "waiting")  # As submitted: its references captured.
    drain(jobs)
    jobs.submit(SECOND, client_key="second")  # Making room removes the first preview, leaving its key's receipt.
    drain(jobs)
    assert receipts(base) == [f".receipt-{first.id}.json"]
    other = key_mark("first") + "f" * 16
    shutil.copytree(base / "waiting", base / "jobs" / other)
    record = json.loads((base / "jobs" / other / "job.json").read_bytes())
    (base / "jobs" / other / "job.json").write_text(json.dumps({**record, "id": other}))
    spoken = len(engine.arguments("speak"))

    for start in ("first", "later"):
        again = runner(base, engine, limits=ONE_TAKE)
        drain(again)
        assert len(engine.arguments("speak")) == spoken, "Nothing of the key ran again."
        assert other not in {job.id for job in again.jobs()}
        assert again.keyed("first") == again.submit(PREVIEW, client_key="first") == again.get(first.id)
        assert again.get(first.id).state == "done"
        (problem,) = again.problems
        assert problem.folder == base / "jobs" / f".copy-{other}"
        if start == "first":
            receipt = base / "jobs" / f".receipt-{first.id}.json"
            assert f"a job that already ended, whose receipt is kept in {receipt}" in problem.text


def test_receipts_kept_within_their_time_are_never_dropped_to_make_room(base):
    """The cold read's case: at the bound on receipts new work is refused, rather than a key still inside its retry
    window forgetting that it ran; once the oldest receipt's time is up, room is made again."""
    engine, clock = FakeEngine(), FakeClock()
    jobs = runner(base, engine, clock=clock, keep=timedelta(hours=1), limits=JobLimits(takes=1, receipts=1))
    first = jobs.submit(PREVIEW, client_key="first")
    drain(jobs)
    clock.advance(timedelta(minutes=30).total_seconds())
    second = jobs.submit(SECOND, client_key="second")  # Removes the first preview: its receipt is the one kept.
    drain(jobs)

    with pytest.raises(JobQueueFullError) as refused:
        jobs.submit(THIRD, client_key="third")
    assert str(refused.value) == f"{FULL_AT_SUBMIT} {RECEIPTS_HELD}"
    assert jobs.submit(PREVIEW, client_key="first") == jobs.get(first.id), "Its receipt still answers its key."
    assert [job.id for job in jobs.jobs()] == [second.id]
    assert len(engine.arguments("speak")) == 4

    clock.advance(timedelta(minutes=31).total_seconds())  # The first receipt's time is up; the second job's is not.
    third = jobs.submit(THIRD, client_key="third")
    drain(jobs)
    assert jobs.get(third.id).state == "done"
    assert jobs.submit(SECOND, client_key="second") == jobs.get(second.id), "Removed, it left its receipt."
    assert receipts(base) == [f".receipt-{second.id}.json"]
    assert len(engine.arguments("speak")) == 6


def test_a_request_too_large_for_its_receipt_is_refused_before_anything_is_kept(base):
    """The cold read's case: a preview whose voices each carry a long text would keep a receipt larger than a start
    reads back, so it is refused at submit, before any engine call."""
    engine = FakeEngine()
    jobs = runner(base, engine)
    with pytest.raises(InvalidInputError) as refused:
        jobs.submit(PREVIEW.model_copy(update={"text": "x" * (MAX_RECEIPT_BYTES // 2)}), client_key="large")
    assert str(refused.value) == TOO_LARGE_TO_KEEP
    assert engine.calls == [] and list((base / "jobs").iterdir()) == []


def test_a_result_too_large_for_its_receipt_ends_its_job_before_it_is_kept(base):
    words = "word " * (MAX_RECEIPT_BYTES // 4)  # Its result keeps the transcript: more than a receipt holds.
    engine = FakeEngine()

    def long_transcript(*, language: str, **_: object) -> EngineTranscript:
        segment = TranscriptionSegment(text=words, language=language, start=0.0, end=1.0)
        draft = TranscriptionDraft(transcript=words, language=language, duration_seconds=1.0, segments=[segment])
        return EngineTranscript(draft, engine.runtime)

    engine.handlers["recognize"] = long_transcript
    jobs = runner(base, engine)
    job = jobs.submit(TRANSCRIBE, client_key="one", attachment=CLIP)
    drain(jobs)

    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].output) == ("failed", None)
    error = ended.stages[0].error
    assert error is not None and (error.code, error.message) == ("invalid_input", TOO_LARGE_TO_KEEP)
    assert len(engine.arguments("recognize")) == 1
    assert receipt_bytes(ended) <= MAX_RECEIPT_BYTES


def test_a_job_kept_from_before_receipts_were_bounded_is_not_removed_with_a_receipt_no_start_reads(base):
    """A record already larger than any receipt is kept until its time is up rather than removed to make room, and
    the writer refuses such a receipt before anything is written."""
    clock = FakeClock()
    jobs = runner(base, FakeEngine(), clock=clock, limits=ONE_TAKE)
    first = jobs.submit(PREVIEW, client_key="first")
    drain(jobs)
    path = base / "jobs" / first.id / "job.json"
    record = json.loads(path.read_bytes())
    record["stages"][0]["output"]["draft"]["text"] = "x" * MAX_RECEIPT_BYTES
    path.write_text(json.dumps(record))

    again = runner(base, FakeEngine(), clock=clock, limits=ONE_TAKE)
    with pytest.raises(JobQueueFullError, match=FULL_AT_SUBMIT):
        again.submit(SECOND, client_key="second")
    assert again.get(first.id).state == "done" and receipts(base) == []
    with pytest.raises(JobRecordError):
        Receipts(base / "jobs").write(compacted(again.get(first.id)))
    assert [path.name for path in (base / "jobs").iterdir() if ".receipt-" in path.name] == []

    clock.advance(timedelta(hours=25).total_seconds())
    second = again.submit(SECOND, client_key="second")  # Its time is up: it goes as a purge would, with no receipt.
    assert [job.id for job in again.jobs()] == [second.id] and receipts(base) == []
