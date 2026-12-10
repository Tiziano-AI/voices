"""Lane contract cases 8 to 12: a handover notice for the lane's grant ends its worker at once, wherever it is (idle,
loading, calling, just after its bind), and the grant goes back inside the host's 30 seconds; a bind answered
``host_changing`` under a live notice is not sent again. A job stopped mid-call goes back to the queue only when it
was not cancelled, and nothing it produced was published. A notice that cannot be validated stops new dispatch and
ends nothing; one for another grant, or older, changes nothing."""

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from fakes import slot_host
from fakes.slot_host import NOTICE_REASON, WAIT_REASONS
from job_scenarios import DESIGN
from spark_lane_rig import SETTINGS, Reports, Rig, alive, attempt, eventually, watch_releases, when

from voices.domain.errors import EngineStoppedError
from voices.jobs.kind import StageContext
from voices.jobs.lane import Attempt, LaneInterruption
from voices.jobs.model import WaitCode
from voices.jobs.runner import JobRunner
from voices.jobs.store import JobStore
from voices.spark import lane_setup as said
from voices.spark.lane import SlotLane
from voices.spark.worker_engine import WorkerEngine
from voices.store.library_store import list_voice_records

HANDED_OVER = said.handed_over(NOTICE_REASON)
OTHER_GRANT = "voices-00000000-0000-4000-8000-000000000000"


def design(engine: WorkerEngine) -> object:
    return engine.design(text="Hello.", instruct="Warm.", language="English")


def reached(rig: Rig, event: str, count: int = 1) -> bool:
    return [entry["event"] for entry in rig.engine_events()].count(event) >= count


def times_of(rig: Rig, operation: str) -> list[float]:
    seen: list[float] = []
    rig.on_call(lambda call: seen.append(rig.clock.now()) if call["operation"] == operation else None)
    return seen


def given_back(rig: Rig, lane: SlotLane, pid: int, releases: list[list[int]]) -> None:
    """The worker is reaped before any release, and one release gives the GPU back while the notice is live and
    clears it; nothing stays recorded."""
    eventually(lambda: not alive(pid))
    eventually(lambda: lane.phase == "idle")
    assert releases and all(living == [] for living in releases) and not rig.recorded()
    assert [entry["outcome"] for entry in rig.host.released] == ["returned"]
    assert not rig.host.notice.exists()


def test_case_8_a_notice_for_an_idle_workers_grant_ends_it_at_once_and_releases_every_quarter_second(rig: Rig):
    rig.host.inject("release", slot_host.wait(*WAIT_REASONS["custody"]))
    releases, released = watch_releases(rig), times_of(rig, "release")
    lane = rig.lane(settings=replace(SETTINGS, quiet=180.0))
    rig.clock.real.add("voices-lane-keeper")  # Its quiet period runs in real time, so the notice lands inside it.
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)
    lane.call(job, lambda: design(engine))
    lane.idle()
    eventually(lambda: ("voices-lane-keeper", 5.0) in rig.clock.waits)  # Kept warm, reading the status every 5 s.
    pid = rig.worker_pids()[0]

    rig.host.publish_notice(rig.grant(), age=12.0)

    eventually(lambda: len(released) == 2)
    assert released[1] - released[0] == 0.25  # The first answered wait; while the notice is live, every 0.25 s.
    given_back(rig, lane, pid, releases)


@pytest.mark.parametrize("age, killed_within", [(26.0, (0.0, 1.5)), (0.0, (1.8, 6.0))], ids=["late", "fresh"])
def test_case_8_the_stop_keeps_three_of_the_hosts_30_seconds_for_the_release(rig: Rig, age, killed_within):
    """A worker ignoring SIGTERM with a 2 s grace: SIGKILL comes at once when the notice leaves 4 s, after the grace
    when it leaves 30."""
    rig.plan(ignore_term=True)
    lane = rig.lane(grace=2.0)
    lane.ensure_worker(attempt("design"))
    pid = rig.worker_pids()[0]

    published = time.monotonic()
    rig.host.publish_notice(rig.grant(), age=age)
    eventually(lambda: not alive(pid))

    low, high = killed_within
    assert low <= time.monotonic() - published < high
    eventually(lambda: lane.phase == "idle")


def test_case_9_a_notice_during_a_load_ends_the_worker_and_requeues_the_job(rig: Rig):
    rig.plan(faults={"load": {"sleep": 30}})
    releases = watch_releases(rig)
    lane = rig.lane()
    job = attempt("design")
    when(lambda: reached(rig, "load"), lambda: rig.host.publish_notice(rig.grant()))

    with pytest.raises(LaneInterruption) as stopped:
        lane.ensure_worker(job)

    assert (stopped.value.code, stopped.value.text, stopped.value.holder) == ("dgx_handover", HANDED_OVER, None)
    given_back(rig, lane, rig.worker_pids()[0], releases)


def test_case_10_a_notice_during_a_call_ends_it_unpublished_and_requeues_the_job(rig: Rig):
    rig.plan(faults={"design": {"sleep": 30}})
    releases = watch_releases(rig)
    lane = rig.lane()
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)
    when(lambda: reached(rig, "design"), lambda: rig.host.publish_notice(rig.grant()))

    with pytest.raises(LaneInterruption) as stopped:
        lane.call(job, lambda: design(engine))

    assert (stopped.value.code, stopped.value.text) == ("dgx_handover", HANDED_OVER)
    assert list((rig.root / "calls").iterdir()) == []
    given_back(rig, lane, rig.worker_pids()[0], releases)


def test_case_10_a_call_cancelled_as_the_notice_lands_ends_cancelled(rig: Rig):
    rig.plan(faults={"design": {"sleep": 30}})
    lane = rig.lane()
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)

    def cancel_then_reclaim() -> None:
        job.cancelled.set()
        rig.host.publish_notice(rig.grant())

    when(lambda: reached(rig, "design"), cancel_then_reclaim)
    with pytest.raises(EngineStoppedError, match="cancelled"):
        lane.call(job, lambda: design(engine))
    eventually(lambda: lane.phase == "idle")


def test_case_10_a_batch_keeps_the_row_it_published_and_runs_the_stopped_row_again(rig: Rig, tmp_path: Path):
    rig.plan(faults={"design": {"sleep": 0.8}})
    lane = rig.lane()
    context = StageContext(WorkerEngine(lane), tmp_path / "library", tmp_path / "outputs")
    jobs = JobRunner(JobStore(tmp_path / "jobs"), context, lane)
    job = jobs.submit(DESIGN, client_key="pack")
    when(lambda: reached(rig, "design", 2), lambda: rig.host.publish_notice(rig.grant()))

    assert jobs.step() and jobs.step()  # The first row is published; the second is stopped mid-call.

    stopped = jobs.get(job.id)
    assert [stage.state for stage in stopped.stages] == ["done", "pending"]
    assert stopped.state == "queued" and stopped.reason is not None
    assert (stopped.reason.code, stopped.reason.text) == ("dgx_handover", HANDED_OVER)
    while jobs.step():
        pass
    done = jobs.get(job.id)
    assert done.state == "done" and [stage.result for stage in done.stages] == [
        {"voice_id": "warm_narrator"},
        {"voice_id": "bright_host"},
    ]
    texts = [entry["text"] for entry in rig.engine_events() if entry["event"] == "design"]
    assert texts == ["Hello there.", "Good morning.", "Good morning."]  # The published row never ran again.
    assert sorted(record.id for record in list_voice_records(tmp_path / "library")) == ["bright_host", "warm_narrator"]
    assert len(rig.host.acquired) == 2 and len(set(rig.worker_pids())) == 2


def bound_grant(call: dict[str, object]) -> str:
    args = call["args"]
    assert isinstance(args, list)
    return str(args[args.index("--grant") + 1])


def test_case_11_a_notice_just_after_the_bind_admit_keeps_the_barrier_shut(rig: Rig):
    releases = watch_releases(rig)
    rig.on_call(lambda call: rig.host.publish_notice(bound_grant(call)) if call["operation"] == "bind" else None)
    lane = rig.lane()

    with pytest.raises(LaneInterruption) as stopped:
        lane.ensure_worker(attempt("design"))

    assert stopped.value.code == "dgx_handover"
    assert not reached(rig, "imported")  # It never passed its barrier.
    given_back(rig, lane, rig.worker_pids()[0], releases)


def test_case_12_a_bind_host_changing_under_a_live_notice_is_not_sent_again(rig: Rig):
    rig.host.inject("bind", slot_host.wait(*WAIT_REASONS["handover"]))
    releases, bound, released = watch_releases(rig), times_of(rig, "bind"), times_of(rig, "release")
    first_bind = lambda call: call["operation"] == "bind" and len(bound) == 1  # noqa: E731
    rig.on_call(lambda call: rig.host.publish_notice(bound_grant(call)) if first_bind(call) else None)
    lane = rig.lane()

    lane.ensure_worker(attempt("design"))  # The next ask, 13 s after that wait, gets a new grant and worker.

    first, second = rig.worker_pids()
    assert first != second and releases[0] == [] and released == bound[:1]  # No retry: kill, reap, release.
    operations = [call["operation"] for call in rig.calls()]
    assert operations == ["reserve", "bind", "release", "reserve", "bind", "status"]
    assert [entry["outcome"] for entry in rig.host.released] == ["returned"]
    assert not alive(first) and lane.phase == "bound"


def test_a_notice_for_another_grant_or_older_than_30_seconds_changes_nothing(rig: Rig):
    lane = rig.lane()
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)
    for grant, age in ((OTHER_GRANT, 0.0), (rig.grant(), 30.5)):
        rig.host.publish_notice(grant, age=age)
        time.sleep(0.2)  # Ten of the watchdog's reads.
        lane.call(job, lambda: design(engine))
    assert len(set(rig.worker_pids())) == 1 and alive(rig.worker_pids()[0])
    assert rig.calls("release") == [] and lane.phase == "bound"


@dataclass
class Fixing(Reports):
    """Reports that fix the notice as soon as the job shows it cannot be read."""

    fix: Callable[[], None] = lambda: None

    def __call__(self, attempt: Attempt, code: WaitCode, text: str, holder: str | None) -> None:
        super().__call__(attempt, code, text, holder)
        if code == "dgx_handover":
            self.fix()


FAULTS = {
    "symlink": ({"symlink": True}, "is a symbolic link"),
    "shared": ({"mode": 0o644}, "can be read or changed by other users"),
    "not_json": ({"raw": b"{grant"}, "is not one JSON object"),
    "extra_key": (
        {"raw": b'{"grant":"g","requested_by":"p","requested_at":1,"reason":"r","x":1}'},
        "does not hold exactly a grant, a requester, a time and a reason",
    ),
    "too_large": ({"reason": "x" * 70_000}, "is larger than 64 KiB"),
}


@pytest.mark.parametrize("variant, why", FAULTS.values(), ids=FAULTS.keys())
def test_a_notice_that_cannot_be_validated_stops_new_dispatch_and_ends_nothing(rig: Rig, variant, why: str):
    rig.plan(faults={"design": {"sleep": 0.3}})
    lane = rig.lane()
    engine, job = WorkerEngine(lane), attempt("design")
    lane.ensure_worker(job)
    when(lambda: reached(rig, "design"), lambda: rig.host.publish_notice(rig.grant(), **variant))

    lane.call(job, lambda: design(engine))  # The request under way finishes.
    with pytest.raises(LaneInterruption) as held:
        lane.call(job, lambda: design(engine))  # The next is never sent.

    assert (held.value.code, held.value.text) == ("dgx_handover", said.notice_fault(rig.host.notice, why))
    reports = Fixing(fix=rig.host.withdraw_notice)
    again = attempt("design", reports=reports)
    lane.ensure_worker(again)  # It waits, saying why, until the notice is fixed.
    lane.call(again, lambda: design(engine))
    assert reports.seen[0] == ("dgx_handover", held.value.text, None)
    assert len(rig.worker_pids()) == 1 and alive(rig.worker_pids()[0])
    assert rig.calls("release") == [] and [entry["event"] for entry in rig.engine_events()].count("design") == 2


def test_nothing_is_asked_while_the_notice_cannot_be_validated(rig: Rig):
    rig.host.publish_notice(OTHER_GRANT, raw=b"[]")
    reports = Fixing(fix=rig.host.withdraw_notice)
    lane = rig.lane()

    lane.ensure_worker(attempt("design", reports=reports))

    assert reports.seen[0][0] == "dgx_handover" and "is not one JSON object" in reports.seen[0][1]
    assert [call["operation"] for call in rig.calls()] == ["reserve", "bind", "status"]  # All after the fix.
