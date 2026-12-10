"""Removing a kept job never lets one request publish twice or run twice.

A job removed to make room, or purged, is hidden in one rename made durable before the receipts its publications
left are released (``voices.jobs.retire``), so a fault at any step leaves either the job with its receipts or a
hidden folder that the next purge or start finishes; a later submission never trips over a job half gone. A finished
job removed to make room leaves its key's receipt, so its key and its id answer with the job as it ended, and a
repeat of its request does not run it again, in this process or after a restart. That receipt names what each of its
takes published, even a publication a crash kept from being recorded; while a journal cannot say, the job stays.
"""

import errno
import os

import pytest
from fakes.engine import FakeEngine
from helpers import make_design_draft, seed_voice
from job_scenarios import PREVIEW, drain, runner
from studio_app import run, studio_client

from voices.domain.errors import JobKeyConflictError, JobNotFoundError, JobQueueFullError, JobStoreUnwritableError
from voices.edge.job_views import job_views
from voices.jobs.runner import JobRunner
from voices.jobs.stages import publish_speech, save_voice
from voices.jobs.store import JobStore
from voices.jobs.takes import FULL_AT_SUBMIT, JobLimits, Purpose, TakeIntent
from voices.store import durable
from voices.store.library_store import finalize_voice_record
from voices.store.output_store import list_output_artifacts

ONE_TAKE = JobLimits(takes=1)
SECOND = PREVIEW.model_copy(update={"text": "Second."})


@pytest.fixture
def base(tmp_path):
    seed_voice(tmp_path / "library", "test_voice")
    seed_voice(tmp_path / "library", "second_voice")
    return tmp_path


def refuse(*_args: object) -> None:
    raise OSError(errno.EIO, "injected disk fault")


def pairs(base) -> int:
    return len(list_output_artifacts(base / "outputs", "test_voice"))


def exported_unrecorded(base, jobs: JobRunner) -> tuple[str, Purpose]:
    """Finish a preview and export its first take, published but its result never recorded, so only the outputs'
    receipt knows it was published; return the job and the export as a retry asks for it."""
    job = jobs.submit(PREVIEW, client_key="first")
    drain(jobs)

    def export(intent: TakeIntent, publication_id: str):
        return publish_speech(intent.record, intent.audio, publication_id, jobs.context)

    def published_then_died(intent: TakeIntent, publication_id: str):
        export(intent, publication_id)
        raise OSError("died after publishing")

    dying = Purpose("export", base / "outputs", TakeIntent, published_then_died, "Spent.")
    with pytest.raises(OSError, match="died after publishing"):
        jobs.takes.publish(job.id, 0, "asked", dying)
    assert pairs(base) == 1
    return job.id, Purpose("export", base / "outputs", TakeIntent, export, "Spent.")


def test_a_removal_cut_short_before_its_job_is_hidden_leaves_a_retried_export_its_first_pair(base, monkeypatch):
    """The cold read's first window: the receipt must outlive every step before the job is out of reach."""
    jobs = runner(base, FakeEngine(), limits=ONE_TAKE)
    job_id, export = exported_unrecorded(base, jobs)
    rename = durable.rename

    def refuse_hiding(dir_fd: int, source: str, target: str) -> None:
        if target.startswith(".gone-"):
            refuse()
        rename(dir_fd, source, target)

    with monkeypatch.context() as patch:
        patch.setattr(durable, "rename", refuse_hiding)
        with pytest.raises(JobStoreUnwritableError):
            jobs.submit(SECOND, client_key="second")  # Making room removes the first preview.

    first = jobs.takes.publish(job_id, 0, "asked", export)
    assert jobs.takes.publish(job_id, 0, "asked", export) == first
    assert pairs(base) == 1, "The retry got the pair the export published, not a second one."
    second = jobs.submit(SECOND, client_key="second")
    drain(jobs)
    assert jobs.get(second.id).state == "done" and pairs(base) == 1


@pytest.mark.parametrize("later", ["in the same process", "after a restart"])
def test_a_removal_whose_rename_was_not_flushed_is_finished_later_and_nothing_trips_over_it(base, monkeypatch, later):
    """The cold read's second window: renamed away, its flush refused; the next submission must still work."""
    jobs = runner(base, FakeEngine(), limits=ONE_TAKE)
    job_id, export = exported_unrecorded(base, jobs)
    receipt = base / "outputs" / ".publications" / f"{job_id}.0.export.json"
    flush = JobStore._flush_directory

    def refuse_root(store: JobStore, fd: int) -> None:
        if os.path.samestat(os.fstat(fd), store.root.stat()):
            refuse()
        flush(store, fd)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_flush_directory", refuse_root)
        with pytest.raises(JobStoreUnwritableError):
            jobs.submit(SECOND, client_key="second")
        with pytest.raises(JobNotFoundError):
            jobs.takes.publish(job_id, 0, "asked", export)
    assert receipt.exists(), "Released only once the job's removal is durable."
    assert pairs(base) == 1

    again = jobs if later == "in the same process" else runner(base, FakeEngine(), limits=ONE_TAKE)
    second = again.submit(SECOND, client_key="second")
    drain(again)
    assert again.get(second.id).state == "done"
    assert not receipt.exists() and pairs(base) == 1
    assert sorted(path.name for path in (base / "jobs").iterdir() if not path.name.startswith(".receipt-")) == [
        second.id
    ]


def test_a_finished_preview_removed_to_make_room_answers_its_key_and_never_runs_again(base):
    """The cold read's eviction case: a repeat of the request inside the reconnect window makes no second job."""
    engine = FakeEngine()
    jobs = runner(base, engine, limits=ONE_TAKE)
    first = jobs.submit(PREVIEW, client_key="first")
    drain(jobs)
    second = jobs.submit(SECOND, client_key="second")  # Making room removes the first preview.
    drain(jobs)
    assert [job.id for job in jobs.jobs()] == [second.id]

    for again in (jobs, runner(base, engine, limits=ONE_TAKE)):
        repeat = again.submit(PREVIEW, client_key="first")
        assert (repeat.id, repeat.state) == (first.id, "done")
        assert again.keyed("first") == repeat == again.get(first.id) == again.cancel(first.id)
        with pytest.raises(JobKeyConflictError):
            again.submit(SECOND, client_key="first")
        with pytest.raises(JobNotFoundError):
            again.stage_audio(first.id, 0)
        drain(again)
    assert len(engine.arguments("speak")) == 4, "Two voices for each of the two previews, and nothing more."


def test_the_listener_looks_a_removed_jobs_key_up_and_shows_the_job_as_it_ended(tmp_path):
    seed_voice(tmp_path / "voices", "test_voice")
    one = {"kind": "preview", "voice_ids": ["test_voice"], "text": "One."}
    with studio_client(tmp_path, limits=ONE_TAKE) as client:
        first = run(client, "preview", one, key="first")
        run(client, "preview", {**one, "text": "Two."}, key="second")
        listed = [view["id"] for view in client.get("/api/jobs").json()]
        found = client.get("/api/jobs", params={"client_key": "first"}).json()
        shown = client.get(f"/api/jobs/{first['id']}")
        repeated = client.post("/api/jobs/preview", json={"client_key": "first", "request": one})

    assert first["id"] not in listed
    assert [(view["id"], view["state"]) for view in found] == [(first["id"], "done")]
    assert (shown.status_code, shown.json()["state"]) == (200, "done")
    assert (repeated.status_code, repeated.json()["id"]) == (202, first["id"])


def test_an_export_published_but_not_recorded_is_named_by_the_receipt_its_removal_leaves(base):
    """The cold read's case: removing the job records the pair its export published before that export's own receipt
    goes, so the key's receipt shows it, after a restart too, and nothing is published twice."""
    jobs = runner(base, FakeEngine(), limits=ONE_TAKE)
    job_id, _export = exported_unrecorded(base, jobs)
    journal = base / "outputs" / ".publications" / f"{job_id}.0.export.json"
    (pair,) = list_output_artifacts(base / "outputs", "test_voice")
    jobs.submit(SECOND, client_key="second")  # Making room removes the first preview.
    assert not journal.exists()

    for again in (jobs, runner(base, FakeEngine(), limits=ONE_TAKE)):
        removed = again.get(job_id)
        assert removed.stages[0].result == {
            "export": {
                "voice_id": "test_voice",
                "wav": pair.wav_path.name,
                "sidecar": pair.sidecar_path.name,
                "request_sha256": "asked",
            }
        }
        (view,) = job_views([removed], [removed], removed.since)
        artifact = view.stages[0].artifact
        assert artifact is not None and artifact.audio_url == f"/api/outputs/test_voice/{pair.wav_path.name}"
    assert pairs(base) == 1


def test_a_removal_that_cannot_read_what_an_export_published_keeps_the_job_and_its_receipts(base):
    jobs = runner(base, FakeEngine(), limits=ONE_TAKE)
    job_id, _export = exported_unrecorded(base, jobs)
    journal = base / "outputs" / ".publications" / f"{job_id}.0.export.json"
    whole = journal.read_bytes()
    journal.write_bytes(b"{")

    with pytest.raises(JobQueueFullError, match=FULL_AT_SUBMIT):
        jobs.submit(SECOND, client_key="second")
    assert [job.id for job in jobs.jobs()] == [job_id], "Kept as it was, its intent still waiting."
    assert "intent" in (jobs.get(job_id).stages[0].result or {})["export"]
    assert journal.read_bytes() == b"{" and not (base / "jobs" / f".receipt-{job_id}.json").exists()

    journal.write_bytes(whole)
    jobs.submit(SECOND, client_key="second")
    (pair,) = list_output_artifacts(base / "outputs", "test_voice")
    assert (jobs.get(job_id).stages[0].result or {})["export"]["wav"] == pair.wav_path.name
    assert not journal.exists() and pairs(base) == 1


def test_a_save_published_but_not_recorded_is_named_by_the_receipt_its_removal_leaves(base):
    jobs = runner(base, FakeEngine(), limits=ONE_TAKE)
    job = jobs.submit(PREVIEW, client_key="first")
    drain(jobs)
    voices: list[dict[str, object]] = []

    def prepare(_output, audio: bytes) -> TakeIntent:
        voices.append(finalize_voice_record(make_design_draft("kept_voice"), audio).model_dump(mode="json"))
        return TakeIntent({"voice": voices[-1], "overwrite": False}, audio)

    def saved_then_died(intent: TakeIntent, publication_id: str):
        save_voice(intent.record, intent.audio, publication_id, jobs.context)
        raise OSError("died after saving")

    with pytest.raises(OSError, match="died after saving"):
        jobs.takes.publish(job.id, 0, "asked", Purpose("save", base / "library", prepare, saved_then_died, "Spent."))
    journal = base / "library" / ".publications" / f"{job.id}.0.save.json"
    assert journal.exists() and (base / "library" / "kept_voice").is_dir()

    jobs.submit(SECOND, client_key="second")  # Making room removes the first preview.
    assert jobs.get(job.id).stages[0].result == {
        "save": {"voice_id": "kept_voice", "voice": voices[0], "request_sha256": "asked"}
    }
    assert not journal.exists()
