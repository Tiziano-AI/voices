"""Cancelling a job works at every point it can wait or run, except while a stage publishes."""

import pytest
from fakes.engine import FakeEngine
from fakes.lane import FakeLane, stopped_when_cancelled
from helpers import seed_voice
from job_scenarios import DESIGN, RENDER, drain, runner, speaking

from voices.domain.errors import EngineStoppedError
from voices.jobs.lane import Attempt
from voices.jobs.stages import DesignJob, DesignRow
from voices.store import durable
from voices.store.library_store import list_voice_records
from voices.store.output_store import list_output_artifacts

THREE_ROWS = DesignJob(
    rows=(
        *DESIGN.rows,
        DesignRow(voice_id="calm_guide", instruct="A calm museum guide.", text="Welcome.", language="English"),
    )
)


@pytest.fixture
def library(tmp_path):
    seed_voice(tmp_path / "library", "test_voice")
    return tmp_path / "library"


def renders(base):
    return list_output_artifacts(base / "outputs", "test_voice")


def designed(base):
    return sorted(record.id for record in list_voice_records(base / "library"))


def test_cancelling_a_queued_job_ends_it_at_once_and_it_never_runs(tmp_path, library):
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    first = jobs.submit(RENDER, client_key="first")
    second = jobs.submit(DESIGN, client_key="second")
    cancelled = jobs.cancel(second.id)
    assert (cancelled.state, cancelled.cancel_requested) == ("cancelled", True)
    assert [stage.state for stage in cancelled.stages] == ["cancelled", "cancelled"]
    assert jobs.cancel(second.id) == cancelled  # Cancelling again changes nothing.

    drain(jobs)
    assert jobs.get(first.id).state == "done"
    assert [call.operation for call in engine.calls] == ["speak"]
    assert designed(tmp_path) == ["test_voice"]


def test_cancelling_while_the_lane_waits_for_a_worker_ends_the_job_before_any_call(tmp_path, library):
    engine = FakeEngine()
    lane = FakeLane()
    jobs = runner(tmp_path, engine, lane=lane)
    job = jobs.submit(RENDER, client_key="render")
    seen = []

    def cancelled_while_waiting(attempt: Attempt) -> None:
        attempt.wait("slot_wait", "Another studio holds the GPU.", "studio-b")
        seen.append(jobs.cancel(job.id))
        stopped_when_cancelled(attempt)

    lane.before_worker = cancelled_while_waiting
    drain(jobs)
    assert (seen[0].state, seen[0].cancel_requested) == ("queued", True)
    assert lane.attempts[0].cancelled.is_set()
    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state) == ("cancelled", "cancelled")
    assert lane.named("call") == []
    assert engine.calls == []
    assert renders(tmp_path) == []


def test_a_cancel_that_lands_after_the_worker_is_ready_still_stops_the_call(tmp_path, library):
    engine = FakeEngine()
    lane = FakeLane()
    jobs = runner(tmp_path, engine, lane=lane)
    job = jobs.submit(RENDER, client_key="render")
    lane.before_worker = lambda _attempt: jobs.cancel(job.id) and None
    drain(jobs)
    assert jobs.get(job.id).state == "cancelled"
    assert lane.named("call") == []
    assert engine.calls == []


def test_cancelling_during_a_lane_call_ends_the_attempt_and_publishes_nothing(tmp_path, library):
    engine = FakeEngine()
    lane = FakeLane()
    jobs = runner(tmp_path, engine, lane=lane)
    job = jobs.submit(RENDER, client_key="render")

    def cancelled_mid_call(attempt: Attempt) -> None:
        assert jobs.get(job.id).state == "running"
        jobs.cancel(job.id)
        stopped_when_cancelled(attempt)

    lane.during_call = cancelled_mid_call
    drain(jobs)
    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state, ended.stages[0].error) == ("cancelled", "cancelled", None)
    assert renders(tmp_path) == []
    assert not (tmp_path / "jobs" / job.id / "stage-0.wav").exists()


def test_cancelling_during_an_mlx_call_on_the_mac_discards_the_take_when_it_returns(tmp_path, library):
    def cancelled_mid_call(**_: object):
        jobs.cancel(job.id)  # MLX cannot be stopped: the call runs to its end.
        return engine.audio()

    engine = FakeEngine(speak=cancelled_mid_call)
    jobs = runner(tmp_path, engine)
    job = jobs.submit(RENDER, client_key="render")
    drain(jobs)
    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state) == ("cancelled", "cancelled")
    assert (ended.stages[0].output, ended.stages[0].output_sha256) == (None, None)
    assert renders(tmp_path) == []
    assert not (tmp_path / "jobs" / job.id / "stage-0.wav").exists()


def test_a_call_the_cancel_ended_with_an_error_is_recorded_as_cancelled_not_failed(tmp_path, library):
    def stopped(**_: object):
        jobs.cancel(job.id)
        raise EngineStoppedError("The worker was ended before its call returned.")

    jobs = runner(tmp_path, FakeEngine(speak=stopped))
    job = jobs.submit(RENDER, client_key="render")
    drain(jobs)
    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state, ended.stages[0].error) == ("cancelled", "cancelled", None)


def test_cancelling_between_stages_keeps_what_was_published_and_cancels_the_rest(tmp_path):
    engine = speaking(0.5)
    jobs = runner(tmp_path, engine)
    job = jobs.submit(THREE_ROWS, client_key="pack")
    assert jobs.step()
    assert jobs.get(job.id).state == "running"
    ended = jobs.cancel(job.id)
    assert ended.state == "cancelled"
    assert [stage.state for stage in ended.stages] == ["done", "cancelled", "cancelled"]
    drain(jobs)
    assert designed(tmp_path) == ["warm_narrator"]
    assert len(engine.calls) == 1


def test_a_cancel_while_a_stage_publishes_lets_that_publication_finish_and_cancels_what_follows(tmp_path, monkeypatch):
    lane = FakeLane()
    jobs = runner(tmp_path, speaking(0.5), lane=lane)
    job = jobs.submit(THREE_ROWS, client_key="pack")
    real_rename = durable.rename
    during_publication = []

    def cancel_mid_publication(dir_fd: int, source: str, target: str) -> None:
        if not during_publication and jobs.get(job.id).state == "publishing":
            during_publication.append(None)  # Before cancelling: recording the cancel renames too.
            during_publication[0] = jobs.cancel(job.id)
        real_rename(dir_fd, source, target)

    monkeypatch.setattr(durable, "rename", cancel_mid_publication)
    drain(jobs)
    assert (during_publication[0].state, during_publication[0].cancel_requested) == ("publishing", True)
    assert not lane.attempts[0].cancelled.is_set()  # The lane was never asked to stop a publication.
    ended = jobs.get(job.id)
    assert [stage.state for stage in ended.stages] == ["done", "cancelled", "cancelled"]
    assert ended.stages[0].result == {"voice_id": "warm_narrator"}
    assert ended.state == "cancelled"
    assert designed(tmp_path) == ["warm_narrator"]
    assert len(lane.named("call")) == 1


def test_a_cancel_while_the_last_stage_publishes_leaves_the_job_done(tmp_path, library, monkeypatch):
    jobs = runner(tmp_path, FakeEngine())
    job = jobs.submit(RENDER, client_key="render")
    real_rename = durable.rename
    cancelled = []

    def cancel_mid_publication(dir_fd: int, source: str, target: str) -> None:
        if not cancelled and jobs.get(job.id).state == "publishing":
            cancelled.append(True)  # Before cancelling: recording the cancel renames too.
            jobs.cancel(job.id)
        real_rename(dir_fd, source, target)

    monkeypatch.setattr(durable, "rename", cancel_mid_publication)
    drain(jobs)
    ended = jobs.get(job.id)
    assert (ended.state, ended.cancel_requested, ended.stages[0].state) == ("done", True, "done")
    assert len(renders(tmp_path)) == 1


def test_cancelling_an_ended_job_changes_nothing(tmp_path, library):
    jobs = runner(tmp_path, FakeEngine())
    job = jobs.submit(RENDER, client_key="render")
    drain(jobs)
    done = jobs.get(job.id)
    assert jobs.cancel(job.id) == done
    assert jobs.get(job.id).cancel_requested is False
