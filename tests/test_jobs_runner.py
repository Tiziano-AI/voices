"""The job runner works one queue first in first out, one stage at a time, and says why a job waits."""

import threading

import numpy as np
import pytest
from fakes.clock import START, FakeClock
from fakes.crashing_disk import CrashingDisk
from fakes.engine import FakeEngine
from fakes.lane import FakeLane, interrupted_once
from helpers import make_design_draft, seed_voice
from job_scenarios import DESIGN, PREVIEW, RENDER, drain, runner, speaking, take

from voices.domain.errors import GenerationError, InvalidInputError, JobNotFoundError
from voices.jobs.lane import Attempt
from voices.jobs.stages import DesignJob, DesignRow, PreviewJob, RenderJob
from voices.store import publication
from voices.store.library_store import encode_wav, finalize_voice_record, list_voice_records
from voices.store.output_store import list_output_artifacts


@pytest.fixture
def library(tmp_path):
    seed_voice(tmp_path / "library", "test_voice")
    seed_voice(tmp_path / "library", "second_voice")
    return tmp_path / "library"


def test_jobs_run_in_submit_order_each_finishing_every_stage_before_the_next_starts(tmp_path, library):
    lane = FakeLane()
    engine = FakeEngine()
    jobs = runner(tmp_path, engine, lane=lane)
    first = jobs.submit(RENDER, client_key="first")
    compare = jobs.submit(PREVIEW, client_key="compare")
    last = jobs.submit(RenderJob(voice_id="second_voice", text="Last in line."), client_key="last")

    def one_at_a_time(attempt: Attempt) -> None:
        running = [job.id for job in jobs.jobs(active=True) if job.state == "running"]
        assert running == [attempt.job_id]

    lane.during_call = one_at_a_time
    assert drain(jobs) == 4
    assert [event[:3] for event in lane.events if event[0] != "idle"] == [
        ("ensure", first.id, 0),
        ("call", first.id, 0),
        ("ensure", compare.id, 0),
        ("call", compare.id, 0),
        ("ensure", compare.id, 1),
        ("call", compare.id, 1),
        ("ensure", last.id, 0),
        ("call", last.id, 0),
    ]
    assert lane.events[-1] == ("idle",)
    assert lane.named("ensure")[0][3] == ("base",)
    assert [call.arguments["text"] for call in engine.calls] == [
        "Hello from the queue.",
        "One line, two voices.",
        "One line, two voices.",
        "Last in line.",
    ]
    assert [jobs.get(job.id).state for job in (first, compare, last)] == ["done", "done", "done"]


def test_a_render_publishes_its_pair_and_a_preview_keeps_each_take_for_the_caller(tmp_path, library):
    jobs = runner(tmp_path, speaking(0.25))
    render = jobs.submit(RENDER, client_key="render")
    compare = jobs.submit(PREVIEW, client_key="compare")
    drain(jobs)

    published = jobs.get(render.id).stages[0].result
    (artifact,) = list_output_artifacts(tmp_path / "outputs", "test_voice")
    assert published == {"voice_id": "test_voice", "wav": artifact.wav_path.name, "sidecar": artifact.sidecar_path.name}
    assert artifact.wav_path.read_bytes() == take(0.25)
    preview = jobs.get(compare.id)
    assert [stage.result for stage in preview.stages] == [None, None]
    assert [stage.output["draft"]["voice_id"] for stage in preview.stages if stage.output] == [
        "test_voice",
        "second_voice",
    ]
    assert jobs.stage_audio(compare.id, 1) == take(0.25)
    assert list_output_artifacts(tmp_path / "outputs", "second_voice") == []
    with pytest.raises(JobNotFoundError):
        jobs.stage_audio(compare.id, 2)
    with pytest.raises(JobNotFoundError):
        jobs.get("0" * 32)


def test_a_design_job_saves_one_voice_per_row(tmp_path):
    jobs = runner(tmp_path, speaking(0.5))
    job = jobs.submit(DESIGN, client_key="pack")
    drain(jobs)
    assert [stage.result for stage in jobs.get(job.id).stages] == [
        {"voice_id": "warm_narrator"},
        {"voice_id": "bright_host"},
    ]
    assert sorted(record.id for record in list_voice_records(tmp_path / "library")) == ["bright_host", "warm_narrator"]
    assert (tmp_path / "library" / "warm_narrator" / "reference.wav").read_bytes() == take(0.5)


def test_a_job_queued_behind_another_says_so_from_the_moment_it_was_submitted(tmp_path, library):
    clock = FakeClock()
    jobs = runner(tmp_path, FakeEngine(), clock=clock)
    jobs.submit(RENDER, client_key="first")
    clock.advance(7)
    second = jobs.submit(PREVIEW, client_key="second")
    assert second.state == "queued"
    assert second.reason is not None
    assert (second.reason.code, second.reason.since) == ("behind_job", clock.now)
    assert [stage.state for stage in second.stages] == ["pending", "pending"]


def test_a_job_shows_each_reason_it_waits_for_a_worker_and_since_when(tmp_path, library):
    clock = FakeClock()
    lane = FakeLane()
    jobs = runner(tmp_path, FakeEngine(), lane=lane, clock=clock)
    job = jobs.submit(RENDER, client_key="render")
    seen = []

    def slow_worker(attempt: Attempt) -> None:
        attempt.wait("slot_wait", "Another studio holds the GPU.", "studio-b")
        seen.append(jobs.get(job.id).reason)
        clock.advance(30)
        attempt.wait("slot_wait", "Another studio holds the GPU.", "studio-b")
        seen.append(jobs.get(job.id).reason)
        clock.advance(5)
        attempt.wait("loading_model", "Loading the speech model.")
        seen.append(jobs.get(job.id).reason)

    def late_report(attempt: Attempt) -> None:
        attempt.wait("slot_wait", "Too late: the call has started.")
        seen.append(jobs.get(job.id).state)

    lane.before_worker, lane.during_call = slow_worker, late_report
    drain(jobs)
    assert [(reason.code, reason.holder, reason.since) for reason in seen[:3]] == [
        ("slot_wait", "studio-b", START),
        ("slot_wait", "studio-b", START),
        ("loading_model", None, clock.now),
    ]
    assert seen[3] == "running"
    done = jobs.get(job.id)
    assert (done.state, done.reason) == ("done", None)


@pytest.mark.parametrize("where", ["before_worker", "during_call"])
def test_a_stage_the_lane_ends_for_a_handover_is_queued_again_and_publishes_once(tmp_path, library, where):
    lane = FakeLane()
    setattr(lane, where, interrupted_once("dgx_handover", "The other studio took the GPU.", "studio-b"))
    engine = FakeEngine()
    jobs = runner(tmp_path, engine, lane=lane)
    job = jobs.submit(RENDER, client_key="render")

    assert jobs.step()
    requeued = jobs.get(job.id)
    assert requeued.state == "queued"
    assert requeued.reason is not None
    assert (requeued.reason.code, requeued.reason.holder) == ("dgx_handover", "studio-b")
    assert (requeued.stages[0].state, requeued.stages[0].attempt) == ("pending", None)
    drain(jobs)
    assert jobs.get(job.id).state == "done"
    assert len(engine.calls) == 1
    assert len(list_output_artifacts(tmp_path / "outputs", "test_voice")) == 1
    assert len({attempt.attempt_id for attempt in lane.attempts}) == 2


def test_a_lane_that_cannot_get_a_worker_fails_the_job_and_the_queue_moves_on(tmp_path, library):
    def no_worker(attempt: Attempt) -> None:
        if attempt.roles == frozenset(("design",)):
            raise GenerationError("The worker could not load the design model.")

    engine = speaking(0.5)
    jobs = runner(tmp_path, engine, lane=FakeLane(before_worker=no_worker))
    design = jobs.submit(DESIGN, client_key="pack")
    render = jobs.submit(RENDER, client_key="render")
    drain(jobs)
    failed = jobs.get(design.id)
    assert failed.state == "failed"
    assert [(stage.state, stage.error.code if stage.error else None) for stage in failed.stages] == [
        ("failed", "generation"),
        ("failed", "generation"),
    ]
    assert jobs.get(render.id).state == "done"
    assert [call.operation for call in engine.calls] == ["speak"]


def test_a_failed_engine_call_fails_its_stage_leaves_no_take_and_the_next_stage_runs(tmp_path, library):
    def broken(**_: object):
        if len(engine.calls) == 1:  # Only the first take fails.
            raise GenerationError("The model produced no audio.")
        return engine.audio()

    engine = FakeEngine(speak=broken)
    jobs = runner(tmp_path, engine)
    job = jobs.submit(PREVIEW, client_key="compare")
    drain(jobs)
    ended = jobs.get(job.id)
    assert ended.state == "failed"
    assert [stage.state for stage in ended.stages] == ["failed", "done"]
    assert ended.stages[0].error is not None
    assert ended.stages[0].error.message == "The model produced no audio."
    assert not (tmp_path / "jobs" / job.id / "stage-0.wav").exists()


def test_a_fault_inside_voices_is_recorded_as_internal_rather_than_raised(tmp_path, library):
    def fault(**_: object):
        raise RuntimeError("index out of range")

    jobs = runner(tmp_path, FakeEngine(speak=fault))
    job = jobs.submit(RENDER, client_key="render")
    drain(jobs)
    error = jobs.get(job.id).stages[0].error
    assert error is not None
    assert (error.code, error.message) == ("internal", "RuntimeError: index out of range")


def test_a_publication_refused_by_the_library_fails_the_stage_and_keeps_what_is_there(tmp_path):
    def another_writer_saves_first(**_: object):
        wav = encode_wav(np.zeros(1200, dtype=np.float32), 24_000)
        record = finalize_voice_record(make_design_draft("warm_narrator"), wav)
        publication.publish_voice(tmp_path / "library", record, wav, overwrite=False, publication_id="other-writer")
        return engine.audio()

    engine = FakeEngine(design=another_writer_saves_first)
    jobs = runner(tmp_path, engine)
    job = jobs.submit(DesignJob(rows=DESIGN.rows[:1]), client_key="pack")
    drain(jobs)
    stage = jobs.get(job.id).stages[0]
    assert stage.state == "failed"
    assert stage.error is not None
    assert stage.error.code == "voice_already_exists"
    reference = (tmp_path / "library" / "warm_narrator" / "reference.wav").read_bytes()
    assert reference == encode_wav(np.zeros(1200, dtype=np.float32), 24_000)


def test_speech_uses_the_reference_captured_at_submit_even_when_the_voice_changes_before_it_runs(tmp_path, library):
    original = (library / "test_voice" / "reference.wav").read_bytes()
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    job = jobs.submit(RENDER, client_key="render")
    replacement = encode_wav(np.full(2400, 0.75, dtype=np.float32), 24_000)
    record = finalize_voice_record(make_design_draft("test_voice"), replacement)
    publication.publish_voice(library, record, replacement, overwrite=True, publication_id="replace")

    drain(jobs)
    assert engine.arguments("speak")[0]["reference_audio"] == original
    (artifact,) = list_output_artifacts(tmp_path / "outputs", "test_voice")
    assert artifact.record.reference_sha256 == jobs.get(job.id).stages[0].input["voice"]["reference_sha256"]
    assert artifact.record.reference_sha256 != record.reference_sha256


def test_what_cannot_be_captured_fails_its_own_stage_and_a_whole_invalid_request_is_refused(tmp_path, library):
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    mixed = jobs.submit(PreviewJob(voice_ids=("test_voice", "missing_voice"), text="Hi."), client_key="mixed")
    assert [stage.state for stage in mixed.stages] == ["pending", "failed"]
    assert mixed.stages[1].error is not None
    assert mixed.stages[1].error.code == "voice_not_found"

    no_text = DesignJob(rows=(DesignRow(voice_id="quiet_one", instruct="Soft.", language="English"),))
    hopeless = jobs.submit(no_text, client_key="hopeless")
    assert hopeless.state == "failed"
    assert hopeless.stages[0].error is not None
    assert "No reference text" in hopeless.stages[0].error.message

    with pytest.raises(InvalidInputError):
        jobs.submit(RenderJob(voice_id="test_voice", text="   "), client_key="blank")
    with pytest.raises(InvalidInputError):
        jobs.submit(PreviewJob(voice_ids=(), text="Hi."), client_key="nobody")
    assert [job.client_key for job in jobs.jobs()] == ["mixed", "hopeless"]
    assert sorted(path.name for path in (tmp_path / "jobs").iterdir()) == sorted((mixed.id, hopeless.id))

    drain(jobs)
    assert jobs.get(mixed.id).state == "failed"
    assert len(engine.calls) == 1


def test_the_lane_hears_when_the_queue_empties_and_when_the_gpu_is_wanted_back(tmp_path, library):
    lane = FakeLane()
    jobs = runner(tmp_path, FakeEngine(), lane=lane)
    jobs.submit(RENDER, client_key="one")
    drain(jobs)
    drain(jobs)  # Still idle: the lane hears it once.
    jobs.release_now()
    jobs.submit(PREVIEW, client_key="two")
    drain(jobs)
    assert [event[0] for event in lane.events] == [
        "ensure",
        "call",
        "idle",
        "release_now",
        "ensure",
        "call",
        "ensure",
        "call",
        "idle",
    ]
    runner(tmp_path / "mac", FakeEngine()).release_now()  # The Mac has no accelerator to give back.


def test_the_background_runner_works_the_queue_and_wakes_whoever_waits(tmp_path, library):
    release = threading.Event()

    def held(**_: object):
        assert release.wait(timeout=10)
        return engine.audio()

    engine = FakeEngine(speak=held)
    jobs = runner(tmp_path, engine)
    jobs.start()
    try:
        job = jobs.submit(RENDER, client_key="render")
        running = jobs.wait(job.id, 10, revision=job.revision)
        assert running.state == "running"
        release.set()
        assert jobs.wait(job.id, 10).state == "done"
    finally:
        release.set()
        jobs.close()
    assert jobs.fault is None


def test_the_mac_store_never_flushes_and_the_spark_store_flushes_every_step(tmp_path, library):
    def flushes(durable: bool) -> list[tuple[str, ...]]:
        base = tmp_path / ("spark" if durable else "mac")
        seed_voice(base / "library", "test_voice")
        with pytest.MonkeyPatch.context() as patch:
            disk = CrashingDisk(patch)
            jobs = runner(base, FakeEngine(), durable=durable)
            job = jobs.submit(RENDER, client_key="render")
            drain(jobs)
        assert jobs.get(job.id).state == "done"
        ours = {"jobs", job.id, f".new-{job.id}"}
        return [effect for effect in disk.trace if effect[0].startswith("sync") and effect[1] in ours]

    assert flushes(durable=False) == []
    assert len(flushes(durable=True)) > 5
