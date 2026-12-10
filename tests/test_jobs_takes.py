"""Reviews as jobs, what previews and reviews keep once they end, and the bounds on jobs and kept takes."""

from datetime import timedelta

import pytest
from fakes.clock import FakeClock
from fakes.engine import FakeEngine
from fakes.lane import FakeLane
from helpers import MOCK_AUDIO, seed_voice
from job_scenarios import PREVIEW, RENDER, drain, runner, take

from voices.domain.errors import InputConflictError, InvalidInputError, JobNotFoundError, JobQueueFullError
from voices.jobs.model import FAILURE_RECORD_BYTES
from voices.jobs.review import ReviewJob
from voices.jobs.stages import publish_speech
from voices.jobs.store import sha256
from voices.jobs.takes import JobLimits, Purpose, TakeIntent
from voices.store.output_store import list_output_artifacts

TAKE = take(0.25)


@pytest.fixture
def library(tmp_path):
    seed_voice(tmp_path / "library", "test_voice")
    seed_voice(tmp_path / "library", "second_voice")
    return tmp_path / "library"


def reviewing(transcript: str | None = None, take: bytes = TAKE) -> ReviewJob:
    return ReviewJob(
        take_sha256=sha256(take), duration_seconds=1.0, language="English", transcript=transcript, fallback_name="Take"
    )


def test_a_review_with_its_transcript_supplied_runs_in_place_without_a_worker(tmp_path):
    lane = FakeLane()
    jobs = runner(tmp_path, FakeEngine.refusing("a supplied transcript needs no model"), lane=lane)

    job = jobs.submit(reviewing("Read aloud."), client_key="review", attachment=TAKE)
    drain(jobs)

    done = jobs.get(job.id)
    assert done.state == "done"
    assert done.stages[0].output is not None
    assert done.stages[0].output["draft"]["transcript"] == "Read aloud."
    assert jobs.stage_audio(job.id, 0) == TAKE
    assert lane.named("ensure") == [] and lane.named("call") == []


def test_a_review_to_transcribe_asks_the_lane_for_speech_recognition(tmp_path, monkeypatch):
    monkeypatch.setattr("voices.workflow.clone_voice.convert_to_reference_audio", lambda *_args: MOCK_AUDIO)
    lane = FakeLane()
    engine = FakeEngine()
    jobs = runner(tmp_path, engine, lane=lane)

    job = jobs.submit(reviewing(), client_key="review", attachment=TAKE)
    drain(jobs)

    assert jobs.get(job.id).state == "done"
    assert lane.named("ensure") == [("ensure", job.id, 0, ("asr",))]
    assert len(engine.arguments("recognize")) == 1


def test_a_review_needs_the_take_it_names_and_no_other_kind_takes_a_file(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())

    for attachment in (None, b"another take"):
        with pytest.raises(InvalidInputError, match="needs the take it names"):
            jobs.submit(reviewing(), client_key="review", attachment=attachment)
    with pytest.raises(InvalidInputError, match="takes no attached file"):
        jobs.submit(RENDER, client_key="render", attachment=TAKE)
    assert jobs.jobs() == []


def test_jobs_past_the_open_bound_are_refused_until_some_end(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine(), limits=JobLimits(open_jobs=2))
    jobs.submit(RENDER, client_key="one")
    jobs.submit(PREVIEW, client_key="two")

    with pytest.raises(JobQueueFullError, match="2 jobs are already waiting or running"):
        jobs.submit(RENDER.model_copy(update={"text": "Three."}), client_key="three")
    drain(jobs)
    assert jobs.submit(RENDER.model_copy(update={"text": "Three."}), client_key="three").state == "queued"


def test_a_new_take_removes_the_oldest_ended_takes_beyond_the_count_bound(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine(), limits=JobLimits(takes=2))
    render = jobs.submit(RENDER, client_key="render")
    first = jobs.submit(PREVIEW, client_key="first")
    second = jobs.submit(PREVIEW.model_copy(update={"text": "Second."}), client_key="second")
    drain(jobs)

    third = jobs.submit(PREVIEW.model_copy(update={"text": "Third."}), client_key="third")

    assert jobs.get(first.id).state == "done", "Removed to make room, its key's receipt answers as it ended."
    with pytest.raises(JobNotFoundError):
        jobs.stage_audio(first.id, 0)
    assert {job.id for job in jobs.jobs()} == {render.id, second.id, third.id}
    assert not (tmp_path / "jobs" / first.id).exists()


def test_takes_still_open_fill_the_room_and_a_new_take_is_refused(tmp_path, library):
    by_count = runner(tmp_path / "count", FakeEngine(), limits=JobLimits(takes=1))
    seed_voice(tmp_path / "count" / "library", "test_voice")
    seed_voice(tmp_path / "count" / "library", "second_voice")
    by_count.submit(PREVIEW, client_key="open")
    with pytest.raises(JobQueueFullError, match="fill the room kept for takes"):
        by_count.submit(PREVIEW.model_copy(update={"text": "Another."}), client_key="refused")

    # Room for one review's take with its record and its failure's room (both count too), not for two.
    by_bytes = runner(tmp_path, FakeEngine(), limits=JobLimits(take_bytes=2 * len(TAKE) + FAILURE_RECORD_BYTES))
    by_bytes.submit(reviewing("Kept."), client_key="open", attachment=TAKE)
    with pytest.raises(JobQueueFullError):
        by_bytes.submit(reviewing("Refused."), client_key="refused", attachment=TAKE)


def test_a_take_publishes_once_and_a_different_ask_is_refused(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())
    job = jobs.submit(PREVIEW, client_key="preview")
    drain(jobs)
    published: list[str] = []

    def publish(intent: TakeIntent, publication_id: str):
        published.append(publication_id)
        return {"bytes": len(intent.audio)}

    export = Purpose("export", tmp_path / "outputs", TakeIntent, publish, "Spent.")
    first = jobs.takes.publish(job.id, 1, "asked", export)
    again = jobs.takes.publish(job.id, 1, "asked", export)
    with pytest.raises(InputConflictError, match="Spent."):
        jobs.takes.publish(job.id, 1, "something else", export)

    assert first == again == {"bytes": len(jobs.stage_audio(job.id, 1)), "request_sha256": "asked"}
    assert published == [f"{job.id}.1.export"]
    assert jobs.get(job.id).stages[1].result == {"export": first}


def test_a_take_publication_keeps_its_intent_until_it_is_recorded_and_publishes_exactly_that_again(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())
    job = jobs.submit(PREVIEW, client_key="preview")
    drain(jobs)
    prepared: list[int] = []
    seen: list[TakeIntent] = []

    def prepare(output, audio: bytes) -> TakeIntent:  # Content that differs each time it is made, as a timestamp does.
        prepared.append(len(prepared))
        return TakeIntent({"made": len(prepared), "draft": output}, audio + bytes(len(prepared)))

    def failing_once(intent: TakeIntent, _publication_id: str):
        seen.append(intent)
        if len(seen) == 1:
            raise OSError("disk went away")
        return {"made": intent.record["made"]}

    keep = Purpose("keep", tmp_path / "outputs", prepare, failing_once, "Spent.")
    with pytest.raises(OSError, match="disk went away"):
        jobs.takes.publish(job.id, 0, "asked", keep)
    pending = jobs.get(job.id).stages[0].result
    assert pending is not None and "intent" in pending["keep"]
    kept = jobs.takes.publish(job.id, 0, "asked", keep)

    assert prepared == [0], "The intent was made once and repeated, not made again."
    assert seen[0] == seen[1]
    assert kept == {"made": 1, "request_sha256": "asked"} == jobs.get(job.id).stages[0].result["keep"]
    assert sorted(path.name for path in (tmp_path / "jobs" / job.id).glob("keep-*")) == []


def test_a_job_removed_after_its_take_was_published_but_not_recorded_leaves_no_receipt_behind(tmp_path, library):
    clock = FakeClock()
    jobs = runner(tmp_path, FakeEngine(), clock=clock)
    job = jobs.submit(PREVIEW, client_key="preview")
    drain(jobs)

    def published_then_died(intent: TakeIntent, publication_id: str):
        publish_speech(intent.record, intent.audio, publication_id, jobs.context)
        raise OSError("died after publishing")

    export = Purpose("export", tmp_path / "outputs", TakeIntent, published_then_died, "Spent.")
    with pytest.raises(OSError, match="died after publishing"):
        jobs.takes.publish(job.id, 0, "asked", export)
    receipt = tmp_path / "outputs" / ".publications" / f"{job.id}.0.export.json"
    assert receipt.exists()

    clock.advance(timedelta(hours=25).total_seconds())
    jobs.room.purge()

    with pytest.raises(JobNotFoundError):
        jobs.get(job.id)
    assert not receipt.exists(), "No receipt outlives the job that could have recorded it."
    assert len(list_output_artifacts(tmp_path / "outputs", "test_voice")) == 1, "What was published stays."
