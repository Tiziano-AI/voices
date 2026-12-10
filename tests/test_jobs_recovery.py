"""A restarted runner puts every job it finds in the right state, and never runs or publishes a stage twice.

The sweep stops the first runner at every disk effect of a job's whole life (submit, run, publish, record), starts a
second runner with an engine whose takes sound different, and submits the same request again. A stage the crashed
disk records as publishing or done keeps the first engine's take and is never run again; any other stage runs once
on the second engine. Either way each stage is published exactly once and nothing staged or hidden is left over.
"""

import json
import os
import re
from pathlib import Path

import pytest
from fakes.clock import FakeClock
from fakes.crashing_disk import Crash, CrashingDisk, disk_state
from fakes.engine import FakeEngine
from helpers import seed_voice
from job_scenarios import DESIGN, PREVIEW, RENDER, drain, runner, speaking, take

from voices.domain.errors import JobNotFoundError
from voices.jobs.stages import JobRequest
from voices.store import durable, publication
from voices.store.library_store import list_voice_records
from voices.store.output_store import list_output_artifacts

FIRST, SECOND = 0.25, 0.75
SEEDED = ["second_voice", "test_voice"]


class Killed(BaseException):
    """The process died inside an engine call or a publication; no handler of the runner sees it."""


def seeded(base: Path) -> Path:
    for voice_id in SEEDED:
        seed_voice(base / "library", voice_id)
    return base


def recorded_states(base: Path) -> list[str]:
    """The stage states the crashed disk holds for its one job, or none when the job never appeared."""
    folders = [path for path in (base / "jobs").glob("*") if re.fullmatch(r"[0-9a-f]{32}", path.name)]
    if not folders:
        return []
    (folder,) = folders
    return [stage["state"] for stage in json.loads((folder / "job.json").read_bytes())["stages"]]


def first_life(base: Path, request: JobRequest, crash_at: int | None) -> list[tuple[str, ...]]:
    with pytest.MonkeyPatch.context() as patch:
        disk = CrashingDisk(patch, crash_at)
        try:
            jobs = runner(base, speaking(FIRST), durable=True)
            jobs.submit(request, client_key="the-job")
            drain(jobs)
        except Crash:
            assert crash_at is not None
    return disk.trace


def assert_published_once(base: Path, request: JobRequest, levels: list[float], job_id: str, jobs) -> None:
    if request is RENDER:
        (artifact,) = list_output_artifacts(base / "outputs", "test_voice")
        assert artifact.wav_path.read_bytes() == take(levels[0])
    elif request is DESIGN:
        ids = [row.voice_id for row in DESIGN.rows]
        assert sorted(record.id for record in list_voice_records(base / "library")) == sorted([*SEEDED, *ids])
        for voice_id, level in zip(ids, levels, strict=True):
            assert (base / "library" / voice_id / "reference.wav").read_bytes() == take(level)
    else:
        assert [jobs.stage_audio(job_id, index) for index in range(len(levels))] == [take(level) for level in levels]
        assert list_output_artifacts(base / "outputs", "test_voice") == []
    for root in (base / "outputs", base / "library"):
        assert publication.recover(root) == []
        journal = root / ".publications"
        assert not journal.exists() or [name for name in os.listdir(journal) if name != ".lock"] == []


@pytest.mark.parametrize("request_", [RENDER, PREVIEW, DESIGN], ids=["render", "preview", "design"])
def test_a_crash_at_any_disk_effect_of_a_job_is_finished_without_running_a_published_stage_again(tmp_path, request_):
    effects = first_life(seeded(tmp_path / "whole"), request_, None)
    assert recorded_states(tmp_path / "whole") in (["done"], ["done", "done"])
    for crash_at in range(1, len(effects) + 1):
        base = seeded(tmp_path / f"crash-{crash_at}")
        first_life(base, request_, crash_at)
        before = recorded_states(base)
        kept = [state in ("publishing", "done") for state in before] or [False] * (1 if request_ is RENDER else 2)

        engine = speaking(SECOND)
        jobs = runner(base, engine, durable=True)
        assert jobs.problems == ()
        job = jobs.submit(request_, client_key="the-job")
        drain(jobs)
        ended = jobs.get(job.id)
        where = f"crash before effect {crash_at}: {effects[crash_at - 1]}"
        assert (ended.state, [stage.state for stage in ended.stages]) == ("done", ["done"] * len(kept)), where
        assert len(engine.calls) == kept.count(False), where
        assert_published_once(base, request_, [FIRST if was else SECOND for was in kept], job.id, jobs)
        assert os.listdir(base / "jobs") == [job.id], where
        assert [name for name in os.listdir(base / "jobs" / job.id) if name.startswith(".")] == [], where


def test_restart_puts_a_running_stage_back_in_the_queue_and_says_why(tmp_path):
    def killed(**_: object):
        raise Killed

    clock = FakeClock()
    jobs = runner(seeded(tmp_path), FakeEngine(speak=killed), clock=clock, durable=True)
    job = jobs.submit(RENDER, client_key="render")
    with pytest.raises(Killed):
        jobs.step()
    assert recorded_states(tmp_path) == ["running"]

    clock.advance(60)
    engine = speaking(SECOND)
    again = runner(tmp_path, engine, clock=clock, durable=True)
    resumed = again.get(job.id)
    assert resumed.state == "queued"
    assert resumed.reason is not None
    assert (resumed.reason.code, resumed.reason.since) == ("service_restarted", clock.now)
    assert (resumed.stages[0].state, resumed.stages[0].attempt) == ("pending", None)
    drain(again)
    assert again.get(job.id).state == "done"
    assert len(engine.calls) == 1
    (artifact,) = list_output_artifacts(tmp_path / "outputs", "test_voice")
    assert artifact.wav_path.read_bytes() == take(SECOND)


def test_queued_jobs_keep_their_place_across_a_restart(tmp_path):
    jobs = runner(seeded(tmp_path), FakeEngine(), durable=True)
    first = jobs.submit(PREVIEW, client_key="first")
    second = jobs.submit(RENDER, client_key="second")
    engine = FakeEngine()
    again = runner(tmp_path, engine, durable=True)
    assert [job.id for job in again.jobs(active=True)] == [first.id, second.id]
    assert {job.reason.code for job in again.jobs() if job.reason} == {"service_restarted"}
    drain(again)
    assert [call.arguments["text"] for call in engine.calls] == [PREVIEW.text, PREVIEW.text, RENDER.text]


def test_a_job_cancelled_while_its_stage_ran_stays_cancelled_after_a_restart(tmp_path):
    def cancelled_then_killed(**_: object):
        jobs.cancel(job.id)
        raise Killed

    jobs = runner(seeded(tmp_path), FakeEngine(speak=cancelled_then_killed), durable=True)
    job = jobs.submit(RENDER, client_key="render")
    with pytest.raises(Killed):
        jobs.step()
    engine = FakeEngine()
    again = runner(tmp_path, engine, durable=True)
    assert (again.get(job.id).state, again.get(job.id).stages[0].state) == ("cancelled", "cancelled")
    drain(again)
    assert engine.calls == []
    assert list_output_artifacts(tmp_path / "outputs", "test_voice") == []


def test_a_publication_cut_short_is_finished_at_restart_even_though_its_job_was_cancelled(tmp_path):
    jobs = runner(tmp_path, speaking(FIRST), durable=True)
    job = jobs.submit(DESIGN, client_key="pack")
    real_rename = durable.rename
    cancelled = []

    def cancel_then_die(dir_fd: int, source: str, target: str) -> None:
        if not cancelled and jobs.get(job.id).state == "publishing":
            cancelled.append(True)  # Before cancelling: recording the cancel renames too.
            jobs.cancel(job.id)
            raise Killed
        real_rename(dir_fd, source, target)

    with pytest.MonkeyPatch.context() as patch, pytest.raises(Killed):
        patch.setattr(durable, "rename", cancel_then_die)
        jobs.step()
    assert recorded_states(tmp_path) == ["publishing", "pending"]

    engine = FakeEngine()
    again = runner(tmp_path, engine, durable=True)
    ended = again.get(job.id)
    assert ended.cancel_requested
    assert (ended.state, [stage.state for stage in ended.stages]) == ("cancelled", ["done", "cancelled"])
    assert [record.id for record in list_voice_records(tmp_path / "library")] == ["warm_narrator"]
    assert (tmp_path / "library" / "warm_narrator" / "reference.wav").read_bytes() == take(FIRST)
    drain(again)
    assert engine.calls == []


def test_a_staged_take_that_changed_on_disk_fails_closed_instead_of_publishing_it(tmp_path):
    def killed(*_args: object, **_kwargs: object):
        raise Killed

    jobs = runner(seeded(tmp_path), speaking(FIRST), durable=True)
    job = jobs.submit(RENDER, client_key="render")
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Killed):
        patch.setattr(publication, "publish_render", killed)
        jobs.step()
    assert recorded_states(tmp_path) == ["publishing"]
    (tmp_path / "jobs" / job.id / "stage-0.wav").write_bytes(take(SECOND))

    engine = FakeEngine()
    again = runner(tmp_path, engine, durable=True)
    ended = again.get(job.id)
    error = ended.stages[0].error
    assert (ended.state, ended.stages[0].state) == ("failed", "failed")
    assert error is not None
    assert error.code == "job_record_damaged"
    assert f"Whether publication '{job.id}.0' already happened is unknown: look in" in error.message
    drain(again)
    assert engine.calls == []
    assert list_output_artifacts(tmp_path / "outputs", "test_voice") == []


def test_a_captured_reference_that_changed_on_disk_fails_its_stage_without_an_engine_call(tmp_path):
    engine = FakeEngine()
    jobs = runner(seeded(tmp_path), engine)
    job = jobs.submit(RENDER, client_key="render")
    (reference,) = (tmp_path / "jobs" / job.id).glob("ref-*.wav")
    reference.write_bytes(b"not the captured reference")
    drain(jobs)
    stage = jobs.get(job.id).stages[0]
    assert (stage.state, stage.error.code if stage.error else None) == ("failed", "job_record_damaged")
    assert engine.calls == []


def test_an_unreadable_record_is_reported_and_left_alone_while_the_other_jobs_resume(tmp_path):
    jobs = runner(seeded(tmp_path), FakeEngine(), durable=True)
    damaged = jobs.submit(RENDER, client_key="damaged")
    healthy = jobs.submit(PREVIEW, client_key="healthy")
    (tmp_path / "jobs" / damaged.id / "job.json").write_bytes(b"{not json")
    left = disk_state(tmp_path / "jobs" / damaged.id)

    again = runner(tmp_path, FakeEngine(), durable=True)
    (problem,) = again.problems
    assert str(tmp_path / "jobs" / damaged.id / "job.json") in problem
    assert "Look at that folder, then remove it." in problem
    with pytest.raises(JobNotFoundError):
        again.get(damaged.id)
    drain(again)
    assert again.get(healthy.id).state == "done"
    assert disk_state(tmp_path / "jobs" / damaged.id) == left


def test_a_receipt_left_by_a_crash_after_the_job_recorded_its_result_is_dropped_at_restart(tmp_path):
    def killed(*_args: object):
        raise Killed

    jobs = runner(seeded(tmp_path), FakeEngine(), durable=True)
    job = jobs.submit(RENDER, client_key="render")
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Killed):
        patch.setattr(publication, "forget", killed)
        jobs.step()
    receipt = tmp_path / "outputs" / ".publications" / f"{job.id}.0.json"
    assert recorded_states(tmp_path) == ["done"]
    assert receipt.exists()

    runner(tmp_path, FakeEngine(), durable=True)
    assert not receipt.exists()
    assert len(list_output_artifacts(tmp_path / "outputs", "test_voice")) == 1


def test_ended_jobs_are_kept_for_a_day_then_removed_and_their_key_may_be_used_again(tmp_path):
    clock = FakeClock()
    jobs = runner(seeded(tmp_path), FakeEngine(), clock=clock, durable=True)
    old = jobs.submit(RENDER, client_key="render")
    drain(jobs)

    clock.advance(23 * 3600)
    assert runner(tmp_path, FakeEngine(), clock=clock, durable=True).get(old.id).state == "done"
    clock.advance(2 * 3600)
    again = runner(tmp_path, FakeEngine(), clock=clock, durable=True)
    with pytest.raises(JobNotFoundError):
        again.get(old.id)
    assert os.listdir(tmp_path / "jobs") == []
    assert again.submit(RENDER, client_key="render").id != old.id


def test_a_running_runner_removes_old_jobs_once_its_queue_empties(tmp_path):
    clock = FakeClock()
    jobs = runner(seeded(tmp_path), FakeEngine(), clock=clock)
    old = jobs.submit(RENDER, client_key="old")
    drain(jobs)
    clock.advance(25 * 3600)
    new = jobs.submit(PREVIEW, client_key="new")
    assert jobs.get(old.id).state == "done"  # Nothing is removed while the queue works.
    drain(jobs)
    assert [job.id for job in jobs.jobs()] == [new.id]
