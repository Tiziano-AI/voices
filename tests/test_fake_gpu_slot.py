"""The stand-in DGX host behaves as the gpu-slot contract says, so lane tests built on it test the lane.

These pin the host behaviour later lane tests depend on: who may call, crashed and rebooted studios, handover
notices in every variant, waiters, the first-bind GPU check, the faults a test queues, and overlap detection.
"""

import fcntl
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fakes import fake_gpu_slot, slot_host
from fakes.slot_host import NOTICE_REASON, WAIT_REASONS, FakeSlotHost

from voices.spark.slot_cli import Admit, Refuse, Released, SlotStatus, SlotUncertain, Wait

GRANT = "voices-0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
SECOND = "voices-11111111-2222-4333-8444-555555555555"
HANDOVER = Wait(GRANT, "host_changing", f"Handover requested by pair-op-17: {NOTICE_REASON}")


@pytest.fixture
def host(tmp_path: Path) -> FakeSlotHost:
    return FakeSlotHost(tmp_path / "home")


@pytest.fixture
def spawn() -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    """Start workers as the service does: children of this process leading their own process groups."""
    children: list[subprocess.Popen[bytes]] = []

    def start() -> subprocess.Popen[bytes]:
        children.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], process_group=0))
        return children[-1]

    yield start
    for child in children:
        stop(child)


def stop(child: subprocess.Popen[bytes]) -> None:
    child.kill()
    child.wait()


def test_the_script_answers_only_python_dash_b_and_the_studio_that_started_it(host):
    def script(*args: str, options: tuple[str, ...] = ("-B",)) -> tuple[int, str]:
        done = subprocess.run([sys.executable, *options, str(host.serve_py), *args], capture_output=True, check=False)
        return done.returncode, done.stdout.decode()

    status = ("gpu-slot", "status", "--owner", "voices", "--json")
    assert script(*status)[0] == 0
    for options in ((), ("-B", "-I"), ("-I",)):
        code, stdout = script(*status, options=options)
        assert code == 2 and '"invalid_arguments"' in stdout
    for args in (
        ("gpu-slot", "status", "--owner", "voices"),
        ("gpu-slot", "status", "--own", "voices", "--json"),
        ("gpu-slot", "release", "--owner", "voices", "--grant", "a/b", "--json"),
        ("gpu-slot", "release", "--owner", "smoothoperator", "--grant", GRANT, "--json"),
        ("gpu-slot", "reserve", "--owner", "voices", "--grant", GRANT, "--pid", "1", "--worker-pid", "1", "--json"),
        ("gpu-slot", "status", "--grant", GRANT, "--json"),
    ):
        assert script(*args)[0] == 2, args
    # This test process is the script's parent, so any other --pid is not the studio.
    code, stdout = script(
        "gpu-slot", "reserve", "--owner", "voices", "--grant", GRANT, "--pid", str(os.getppid()), "--json"
    )
    assert code == 0 and '"dgx_custody_unresolved"' in stdout and "parent" in stdout
    assert host.acquired == []


def test_a_crashed_studios_grant_is_answered_only_by_its_release(host):
    cli = host.cli()
    host.claim("voices", GRANT, server=slot_host.dead_pid())
    for grant in (GRANT, SECOND):
        answer = cli.reserve(grant)
        assert isinstance(answer, Wait) and answer.code == "dgx_custody_unresolved", grant
        assert "server exited on this boot" in answer.reason
    assert cli.status() == SlotStatus("unresolved", None, None, (), "GPU slot custody needs recovery.")
    assert cli.release(GRANT) == Released(GRANT)
    assert cli.reserve(SECOND) == Admit(SECOND)


def test_a_slot_from_an_earlier_boot_is_cleared_by_its_release_or_a_new_cold_ask(host, spawn):
    cli = host.cli()
    assert cli.reserve(GRANT) == Admit(GRANT)
    assert cli.bind(GRANT, spawn().pid) == Admit(GRANT)
    host.reboot()
    assert cli.status() == SlotStatus("unresolved", None, None, (), "GPU slot custody needs recovery.")
    assert cli.release(GRANT) == Released(GRANT)  # No worker check for an earlier boot's slot.
    assert cli.reserve(GRANT) == Admit(GRANT)
    host.reboot()
    assert cli.reserve(SECOND) == Admit(SECOND)
    assert [entry["grant"] for entry in host.acquired] == [GRANT, GRANT, SECOND]


def test_a_live_notice_holds_back_the_bind_of_its_grant_and_its_release_clears_it(host, spawn):
    cli = host.cli()
    assert cli.reserve(GRANT) == Admit(GRANT)
    worker = spawn()
    host.publish_notice(SECOND)
    host.publish_notice(GRANT, age=-5.0)  # The host counts a future-dated notice as live.
    assert cli.bind(GRANT, worker.pid) == HANDOVER
    host.publish_notice(GRANT, age=fake_gpu_slot.NOTICE_SECONDS)
    assert cli.bind(GRANT, worker.pid) == HANDOVER
    host.advance(0.5)
    host.after_call = lambda call: host.publish_notice(GRANT) if call["operation"] == "bind" else None
    assert cli.bind(GRANT, worker.pid) == Admit(GRANT)  # The notice lands just after the bind's admit.
    host.after_call = None
    assert cli.release(GRANT) == Wait(GRANT, "dgx_custody_unresolved", f"Recorded worker {worker.pid} is still running")
    assert host.notice.exists()
    stop(worker)
    assert cli.release(GRANT) == Released(GRANT)
    assert not host.notice.exists()
    host.publish_notice(SECOND)
    assert cli.release(GRANT) == Released(GRANT)  # Acknowledged; another grant's notice stays.
    assert host.notice.exists()


@pytest.mark.parametrize(
    "variant",
    [{"raw": b"{"}, {"raw": b'{"grant": 1}'}, {"mode": 0o644}, {"symlink": True}, {"reason": "x" * 70_000}],
)
def test_a_notice_the_host_cannot_read_makes_reserve_and_release_of_a_held_slot_wait(host, variant):
    cli = host.cli()
    assert cli.reserve(GRANT) == Admit(GRANT)
    host.publish_notice(GRANT, **variant)
    for answer in (cli.reserve(GRANT), cli.release(GRANT)):
        assert answer == Wait(GRANT, "dgx_custody_unresolved", "The handover notice is malformed")
    host.vacate()
    assert cli.release(GRANT) == Released(GRANT)


def test_releases_pass_the_slot_to_a_waiter_keep_a_workerless_yield_or_return_it(host):
    cli = host.cli()
    host.change(posture="standing")
    for grant in (GRANT, SECOND):  # Never bound: the shared services stay yielded.
        assert cli.reserve(grant) == Admit(grant)
        assert cli.release(grant) == Released(grant)
    assert cli.reserve(GRANT) == Admit(GRANT)
    host.stamp_waiter("local-image")
    assert cli.release(GRANT) == Released(GRANT)
    host.advance(fake_gpu_slot.WAITER_SECONDS + 1)  # Local-image never came for it.
    host.change(posture="vacant")
    assert cli.reserve(GRANT) == Admit(GRANT)
    assert cli.release(GRANT) == Released(GRANT)
    assert [entry["outcome"] for entry in host.released] == ["kept_yielded"] * 2 + ["passed_through", "returned"]


def test_a_worker_holding_a_gpu_context_before_its_first_bind_is_refused(host, spawn):
    cli = host.cli()
    assert cli.reserve(GRANT) == Admit(GRANT)
    worker = spawn()
    host.change(gpu_pids=[worker.pid])
    expected = f"Voices worker PID {worker.pid} {fake_gpu_slot.CONTEXT_BEFORE_BIND}"
    assert cli.bind(GRANT, worker.pid) == Wait(GRANT, "dgx_custody_unresolved", expected)
    assert host.slot is not None and host.slot["worker"] is None
    stop(worker)
    assert cli.release(GRANT) == Released(GRANT)  # Never bound, so the host does not wait for it.
    assert cli.reserve(SECOND) == Wait(SECOND, "gpu_in_use", "Foreign GPU compute processes are running")


def test_queued_faults_take_one_call_each_and_act_before_or_after_the_host(host):
    cli = host.cli(timeout=1.0)
    host.inject("reserve", slot_host.hang(), slot_host.hang(after_effect=True), slot_host.refuse("No voices today."))
    assert isinstance(cli.reserve(GRANT), SlotUncertain) and host.acquired == []
    assert isinstance(cli.reserve(GRANT), SlotUncertain) and len(host.acquired) == 1
    assert cli.reserve(GRANT) == Refuse(GRANT, "No voices today.")
    assert cli.reserve(GRANT) == Admit(GRANT)
    host.inject("release", *(slot_host.wait(code, reason) for code, reason in WAIT_REASONS.values()))
    for code, reason in WAIT_REASONS.values():
        assert cli.release(GRANT) == Wait(GRANT, code, reason)
    assert host.slot is not None
    host.inject("release", slot_host.output(b"garbage", status=1, after_effect=True))
    assert isinstance(cli.release(GRANT), SlotUncertain) and host.slot is None
    host.change(intent=True)
    assert cli.reserve(GRANT) == Wait(GRANT, "host_changing", "A DGX start is in progress")
    assert [call["fault"] for call in host.calls()][:4] == ["hang", "hang", "refuse", None]


def test_calls_that_meet_at_the_host_are_logged_as_overlapping(host):
    cli = host.cli()
    assert isinstance(cli.status(), SlotStatus)
    fd = os.open(host.directory / fake_gpu_slot.LOCK, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # Another call is inside the host.
        caller = threading.Thread(target=cli.status)
        caller.start()
        time.sleep(0.3)
    finally:
        os.close(fd)
    caller.join(timeout=5)
    assert [call["overlapped"] for call in host.calls()] == [False, True]
