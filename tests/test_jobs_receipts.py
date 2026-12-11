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


def test_a_restored_same_id_queued_folder_beside_its_completed_receipt_is_set_aside_and_never_runs(base):
    engine = FakeEngine()
    jobs = runner(base, engine, limits=ONE_TAKE)
    first = jobs.submit(PREVIEW, client_key="first")
    shutil.copytree(base / "jobs" / first.id, base / "queued_copy")
    drain(jobs)
    jobs.submit(SECOND, client_key="second")
    drain(jobs)
    assert receipts(base) == [f".receipt-{first.id}.json"]
    shutil.copytree(base / "queued_copy", base / "jobs" / first.id)
    spoken = len(engine.arguments("speak"))

    again = runner(base, engine, limits=ONE_TAKE)
    drain(again)
    assert len(engine.arguments("speak")) == spoken
    assert first.id not in {job.id for job in again.jobs()}
    assert again.keyed("first") == again.get(first.id) and again.get(first.id).state == "done"
    assert (base / "jobs" / f".copy-{first.id}").is_dir()


def test_a_queued_copy_beside_an_unreadable_receipt_for_its_key_does_not_run(base):
    engine = FakeEngine()
    jobs = runner(base, engine, limits=ONE_TAKE)
    first = jobs.submit(PREVIEW, client_key="first")
    shutil.copytree(base / "jobs" / first.id, base / "queued_copy")
    drain(jobs)
    jobs.submit(SECOND, client_key="second")
    drain(jobs)
    (base / "jobs" / f".receipt-{first.id}.json").write_text("{corrupt", encoding="utf-8")
    other = key_mark("first") + "e" * 16
    shutil.copytree(base / "queued_copy", base / "jobs" / other)
    record = json.loads((base / "jobs" / other / "job.json").read_bytes())
    (base / "jobs" / other / "job.json").write_text(json.dumps({**record, "id": other}))
    spoken = len(engine.arguments("speak"))

    again = runner(base, engine, limits=ONE_TAKE)
    drain(again)
    assert len(engine.arguments("speak")) == spoken
    with pytest.raises(JobRecordError):
        again.keyed("first")
    with pytest.raises(JobRecordError):
        again.submit(PREVIEW, client_key="first")


def test_an_unreadable_receipt_counts_toward_receipt_capacity_until_expiry_is_established(base, monkeypatch):
    import errno
    import os

    from voices.jobs import receipts as receipts_mod

    engine, clock = FakeEngine(), FakeClock()
    limits = JobLimits(takes=1, receipts=1)
    jobs = runner(base, engine, clock=clock, keep=timedelta(hours=1), limits=limits)
    first = jobs.submit(PREVIEW, client_key="first")
    drain(jobs)
    clock.advance(timedelta(minutes=30).total_seconds())
    jobs.submit(SECOND, client_key="second")
    drain(jobs)
    assert receipts(base) == [f".receipt-{first.id}.json"]

    real_open = os.open

    def fail_receipt(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if str(path).startswith(".receipt-"):
            raise OSError(errno.EIO, "injected fault")
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(receipts_mod.os, "open", fail_receipt)
        again = runner(base, engine, clock=clock, keep=timedelta(hours=1), limits=limits)
    with pytest.raises(JobQueueFullError, match=RECEIPTS_HELD):
        again.submit(THIRD, client_key="third")
    assert receipts(base) == [f".receipt-{first.id}.json"]

    clock.advance(timedelta(minutes=31).total_seconds())
    third = again.submit(THIRD, client_key="third")
    drain(again)
    assert again.get(third.id).state == "done" and len(receipts(base)) == 1


def test_an_unreadable_uncertain_create_keeps_its_reservation_until_settled_or_removed(base, monkeypatch):
    import errno
    import os

    from voices.domain.errors import JobStoreUnwritableError
    from voices.jobs.store import JobStore

    limits = JobLimits(takes=1, open_jobs=1)
    jobs = runner(base, FakeEngine(), limits=limits)
    flush = JobStore._flush_directory

    def flush_unless_root(store: JobStore, fd: int) -> None:
        if os.path.samestat(os.fstat(fd), store.root.stat()):
            raise OSError(errno.EIO, "injected disk fault")
        flush(store, fd)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_flush_directory", flush_unless_root)
        with pytest.raises(JobStoreUnwritableError):
            jobs.submit(PREVIEW, client_key="one")
    (appeared,) = [path.name for path in (base / "jobs").iterdir()]

    def fail_load(store: JobStore, root_fd: int, job_id: str):
        raise JobRecordError("injected EIO reading job.json")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_load", fail_load)
        with pytest.raises(JobRecordError):
            jobs.keyed("one")

    with pytest.raises(JobQueueFullError):
        jobs.submit(SECOND, client_key="two")
    assert [path.name for path in (base / "jobs").iterdir()] == [appeared]
    found = jobs.keyed("one")
    assert found is not None and found.id == appeared


def test_overlapping_stage_completion_and_export_cannot_pin_finished_job_past_receipt_cap(base, monkeypatch):
    from dataclasses import replace

    from voices.jobs.takes import Purpose, RecordTooLargeError, TakeIntent

    engine = FakeEngine()
    jobs = runner(base, engine, limits=ONE_TAKE)
    job = jobs.submit(PREVIEW, client_key="two")
    assert jobs.step()  # Stage 0 done; stage 1 pending.

    pad = "x" * (MAX_RECEIPT_BYTES - receipt_bytes(jobs.get(job.id)) - 3_000)

    def big_speak(**_kwargs: object):
        clip = engine.audio()
        return replace(clip, runtime=clip.runtime.model_copy(update={"platform": pad}))

    engine.handlers["speak"] = big_speak
    store, real_write = jobs._book.store, jobs._book.store.write_blob
    raced: list[object] = []

    def export_while_stage_writes(job_id: str, name: str, data: bytes) -> str:
        if not raced and name == "stage-1.wav":
            purpose = Purpose(
                "export",
                base / "outputs",
                lambda _out, audio: TakeIntent({"note": "y" * 4_000}, audio),
                lambda _intent, pub_id: {"wav_name": "a.wav", "metadata_name": "a.json", "note": "y" * 4_000},
                "Spent.",
            )
            try:
                raced.append(jobs.takes.publish(job_id, 0, "exp-1", purpose))
            except RecordTooLargeError as refused:
                raced.append(refused)
        return real_write(job_id, name, data)

    monkeypatch.setattr(store, "write_blob", export_while_stage_writes)
    assert jobs.step()
    ended = jobs.get(job.id)
    assert ended.state == "done" and receipt_bytes(ended) <= MAX_RECEIPT_BYTES
    assert len(raced) == 1 and isinstance(raced[0], RecordTooLargeError) and str(raced[0]) == TOO_LARGE_TO_KEEP
    next_job = jobs.submit(SECOND, client_key="next")  # Evicts `job` cleanly with a readable receipt.
    assert jobs.get(job.id).state == "done" and next_job.id != job.id


def test_startup_unreadable_job_folder_reserves_capacity_until_recovered(base, monkeypatch):
    import errno
    import os

    from voices.jobs import store as store_module

    limits = JobLimits(takes=1, open_jobs=1)
    jobs1 = runner(base, FakeEngine(), limits=limits)
    first = jobs1.submit(PREVIEW, client_key="one")
    first_json = base / "jobs" / first.id / "job.json"
    real_open = store_module.os.open

    def fail_job_json(path, flags, *args, **kwargs):
        if str(path) == "job.json":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(store_module.os, "open", fail_job_json)
    jobs2 = runner(base, FakeEngine(), limits=limits)
    assert any(first.id in str(problem.folder) for problem in jobs2.problems)
    with pytest.raises(JobQueueFullError):
        jobs2.submit(SECOND, client_key="two")
    # Byte-bounded limits also reserve conservative failure headroom for unreadable job folders.
    tight_bytes = runner(base, FakeEngine(), limits=JobLimits(open_jobs=4, takes=4, take_bytes=42_174))
    with pytest.raises(JobQueueFullError):
        tight_bytes.submit(SECOND, client_key="two")
    assert [path.name for path in (base / "jobs").iterdir()] == [first.id]

    monkeypatch.undo()
    assert first_json.is_file()
    jobs3 = runner(base, FakeEngine(), limits=limits)
    assert [job.id for job in jobs3.jobs()] == [first.id]


def test_file_in_place_of_job_counts_its_own_bytes_plus_receipt_headroom(base):
    folder = base / "jobs"
    folder.mkdir()
    damaged = folder / ("f" * 32)
    with damaged.open("wb") as file:
        file.truncate(12 * 1024**2)
    # Either the file or receipt alone would fit. Both together fill the budget before the preview arrives.
    budget = damaged.stat().st_size + MAX_RECEIPT_BYTES
    jobs = runner(base, FakeEngine(), limits=JobLimits(take_bytes=budget))
    with pytest.raises(JobQueueFullError):
        jobs.submit(SECOND, client_key="two")
    assert damaged.is_file() and jobs.jobs() == []

    # A symlink at the same name holds only the link's bytes, never its target's.
    target = base / "other-file"
    damaged.rename(target)
    damaged.symlink_to(target)
    assert jobs.submit(SECOND, client_key="two").id != damaged.name
