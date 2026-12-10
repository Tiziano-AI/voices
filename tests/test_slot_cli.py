"""The GPU-slot client runs one bounded ``python -B serve.py gpu-slot`` child per call and trusts only contract replies.

Most tests run the stand-in host's script as a real child, as the service does on a Spark: they check the exact
command line and parent the host sees, UTF-8 whatever the locale, the time and size bounds, the answers of a whole
cycle, lost replies, error exits and a host older than revision 3. ``test_slot_cli_replies`` covers every reply
shape the contract does not define.
"""

import locale
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import fake_gpu_slot, slot_host
from fakes.slot_host import FakeSlotHost

from voices.spark.slot_cli import (
    Admit,
    CommandResult,
    Refuse,
    Released,
    SlotCli,
    SlotStatus,
    SlotUncertain,
    Wait,
    run_command,
)

GRANT = "voices-0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
SECOND = "voices-11111111-2222-4333-8444-555555555555"
HANDOVER_WAIT = "Démarrage de flash-next-f4 « après cette image »."


@pytest.fixture
def host(tmp_path: Path) -> FakeSlotHost:
    return FakeSlotHost(tmp_path / "home")


@pytest.fixture
def worker() -> Iterator[subprocess.Popen[bytes]]:
    """A child of this process leading its own process group, as the service starts its worker."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], process_group=0)
    yield child
    child.kill()
    child.wait()


def _sleeper(**options: object) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **options)


@pytest.mark.parametrize("real_child", [True, False], ids=["subprocess", "in-process"])
def test_a_whole_cycle_sends_the_exact_command_lines_and_reads_each_answer(host, real_child, tmp_path):
    cli = host.cli(subprocess=real_child)
    assert cli.status() == SlotStatus("vacant", None, None, (), "GPU slot is vacant.")
    assert cli.reserve(GRANT) == Admit(GRANT)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], process_group=0)
    try:
        assert cli.bind(GRANT, child.pid) == Admit(GRANT)
        assert cli.status() == SlotStatus("held", GRANT, "voices", (), "GPU slot held by voices.")
        still_running = Wait(GRANT, "dgx_custody_unresolved", f"Recorded worker {child.pid} is still running")
        assert cli.release(GRANT) == still_running  # The host acknowledges an exit; it never evicts.
    finally:
        child.kill()
        child.wait()
    assert cli.release(GRANT) == Released(GRANT)
    assert cli.release(GRANT) == Released(GRANT)  # A grant the host does not hold is acknowledged just the same.

    pid = str(os.getpid())
    assert [call["args"][1:] for call in host.calls()] == [
        ["status", "--owner", "voices", "--json"],
        ["reserve", "--owner", "voices", "--grant", GRANT, "--pid", pid, "--json"],
        ["reserve", "--owner", "voices", "--grant", GRANT, "--pid", pid, "--worker-pid", str(child.pid), "--json"],
        ["status", "--owner", "voices", "--json"],
        *[["release", "--owner", "voices", "--grant", GRANT, "--json"]] * 3,
    ]
    assert {(tuple(call["options"]), call["parent"], call["args"][0]) for call in host.calls()} == {
        (("-B",), os.getpid(), "gpu-slot")
    }
    assert [(entry["grant"], entry["outcome"]) for entry in host.released] == [
        (GRANT, "returned"),
        (GRANT, "acknowledged"),
    ]
    assert len(host.acquired) == 1


def test_only_a_post_grant_child_leading_its_own_process_group_is_bound(host):
    cli = host.cli(subprocess=True)
    early = _sleeper(process_group=0)  # Started before the grant.
    grouped = None
    shared = None
    try:
        assert cli.reserve(GRANT) == Admit(GRANT)
        shared = _sleeper()  # In this process's group.
        grouped = _sleeper(process_group=0)
        for pid in (early.pid, shared.pid, os.getppid(), slot_host.dead_pid()):
            answer = cli.bind(GRANT, pid)
            assert isinstance(answer, Wait) and answer.code == "dgx_custody_unresolved", pid
        assert cli.bind(SECOND, grouped.pid).code == "dgx_custody_unresolved"
        assert host.slot is not None and host.slot["worker"] is None
        assert cli.bind(GRANT, grouped.pid) == Admit(GRANT)
        assert cli.bind(GRANT, grouped.pid) == Admit(GRANT)
        assert cli.bind(GRANT, early.pid).code == "dgx_custody_unresolved"
    finally:
        for child in (early, shared, grouped):
            if child is not None:
                child.kill()
                child.wait()


def test_a_reply_is_read_as_utf8_whatever_the_locale(host, monkeypatch):
    host.inject("reserve", slot_host.wait("host_changing", HANDOVER_WAIT))
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
    monkeypatch.setattr(locale, "getencoding", lambda: "latin-1")
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "latin-1")
    assert host.cli(subprocess=True).reserve(GRANT) == Wait(GRANT, "host_changing", HANDOVER_WAIT)


def test_noise_on_stderr_never_spoils_a_valid_reply(host, capfd):
    host.inject("release", slot_host.noisy_stderr())
    assert host.cli(subprocess=True).release(GRANT) == Released(GRANT)
    assert "not UTF-8" in capfd.readouterr().err  # Shared with the service's own stderr, never parsed.


def test_a_command_that_hangs_is_killed_reaped_and_uncertain_within_its_timeout(host):
    host.inject("reserve", slot_host.hang())
    started = time.monotonic()
    answer = host.cli(subprocess=True, timeout=1.0).reserve(GRANT)
    assert isinstance(answer, SlotUncertain) and answer.exit_status is None
    assert "no answer within 1 s" in answer.reason and answer.grant == GRANT and answer.operation == "reserve"
    assert time.monotonic() - started < 4.0
    assert host.acquired == []  # It hung before the host acted.
    survivors = subprocess.run(["pgrep", "-f", str(host.serve_py)], capture_output=True, text=True)
    assert survivors.stdout == ""


def test_a_lost_reserve_reply_is_uncertain_and_the_same_grant_is_admitted_without_a_second_acquisition(host):
    host.inject("reserve", slot_host.hang(after_effect=True))
    cli = host.cli(subprocess=True, timeout=1.0)
    assert isinstance(cli.reserve(GRANT), SlotUncertain)
    assert host.slot is not None and host.slot["grant"] == GRANT  # The host acted; only its reply was lost.
    assert cli.reserve(GRANT) == Admit(GRANT)
    assert [entry["grant"] for entry in host.acquired] == [GRANT]


def test_a_lost_release_reply_is_uncertain_and_a_repeat_is_acknowledged(host):
    cli = host.cli(subprocess=True, timeout=1.0)
    assert cli.reserve(GRANT) == Admit(GRANT)
    host.inject("release", slot_host.hang(after_effect=True))
    assert isinstance(cli.release(GRANT), SlotUncertain)
    assert host.slot is None
    assert cli.release(GRANT) == Released(GRANT)
    assert [entry["outcome"] for entry in host.released] == ["returned", "acknowledged"]


def test_output_past_the_bound_is_uncertain_and_its_command_killed(host):
    host.inject("status", slot_host.output(b"x" * (4 * 1024 * 1024)))
    started = time.monotonic()
    answer = host.cli(subprocess=True).status()
    assert isinstance(answer, SlotUncertain) and "more than 65536 bytes" in answer.reason
    assert time.monotonic() - started < 4.0


@pytest.mark.parametrize(
    ("fault", "exit_status", "detail"),
    [
        (slot_host.error(1, "dgx_lane_error", "disk busy"), 1, ": disk busy."),
        (slot_host.error(2, "invalid_arguments", "unrecognized arguments"), 2, ": unrecognized arguments."),
        (slot_host.error(1, "invalid_arguments", "wrong code for exit 1"), 1, None),
        (slot_host.error(2, "dgx_lane_error", "wrong code for exit 2"), 2, None),
        (slot_host.error(3, "dgx_lane_error", "no such exit"), 3, None),
        (slot_host.error(1, "dgx_lane_error", " "), 1, None),
        (slot_host.output('{"decision":"error","code":"dgx_lane_error","reason":"x","extra":1}\n', status=1), 1, None),
        (
            slot_host.output('{"decision":"error","decision":"error","code":"dgx_lane_error","reason":"x"}', status=1),
            1,
            None,
        ),
        (slot_host.output(b"Traceback (most recent call last):\n\xff", status=1), 1, None),
        (slot_host.output('{"decision":"admit","owner":"voices","grant":"' + GRANT + '"}\n', status=1), 1, None),
    ],
)
def test_an_error_exit_is_uncertain_and_carries_the_host_reason_only_in_the_contract_shape(
    host, fault, exit_status, detail
):
    host.inject("reserve", fault)
    answer = host.cli(subprocess=True).reserve(GRANT)
    assert isinstance(answer, SlotUncertain) and answer.exit_status == exit_status
    if detail is None:
        assert answer.reason == f"DGX gpu-slot reserve exited {exit_status}."
    else:
        assert answer.reason.endswith(detail)
    assert host.acquired == []


def test_a_host_before_revision_3_refuses_voices_and_leaves_release_and_status_uncertain(host):
    host.change(revision=2)
    cli = host.cli(subprocess=True)
    assert cli.reserve(GRANT) == Refuse(GRANT, fake_gpu_slot.OLDER_HOST)
    release, status = cli.release(GRANT), cli.status()
    assert isinstance(release, SlotUncertain) and release.exit_status == 2
    assert release.reason.endswith(f": {fake_gpu_slot.OLDER_HOST}.")
    assert isinstance(status, SlotUncertain) and status.exit_status == 2
    assert status.reason.endswith(f": {fake_gpu_slot.STATUS_OPTIONS}.")


def test_status_shows_the_holder_and_the_studios_waiting_behind_it(host):
    cli = host.cli()
    host.change(posture="standing")
    assert cli.status() == SlotStatus("busy", None, None, (), "The shared LLM and embeddings use the GPU.")
    host.claim("local-image")
    assert cli.reserve(GRANT) == Wait(GRANT, "gpu_in_use", "GPU slot held by local-image grant local-image-1")
    assert cli.status() == SlotStatus("busy", None, "local-image", ("voices",), "GPU slot held by local-image.")
    host.vacate()
    assert cli.reserve(GRANT) == Admit(GRANT)
    host.stamp_waiter("local-image")
    assert cli.status() == SlotStatus("held", GRANT, "voices", ("local-image",), "GPU slot held by voices.")
    host.advance(fake_gpu_slot.WAITER_SECONDS + 1)
    assert cli.status() == SlotStatus("held", GRANT, "voices", (), "GPU slot held by voices.")
    host.inject("status", slot_host.four_key_status())
    older = cli.status()
    assert isinstance(older, SlotUncertain) and "before revision 3" in older.reason
    host.change(unresolved=True)
    assert cli.status() == SlotStatus("unresolved", None, None, (), "GPU slot custody needs recovery.")


def test_nothing_runs_without_a_serve_py_file(tmp_path):
    calls: list[list[str]] = []

    def run(argv, timeout):
        calls.append(list(argv))
        return CommandResult(0, b"{}")

    (tmp_path / "folder").mkdir()
    for serve_py in (tmp_path / "missing.py", tmp_path / "folder"):
        answer = SlotCli(serve_py, Path(sys.executable), run=run).reserve(GRANT)
        assert isinstance(answer, SlotUncertain) and "was not run" in answer.reason
    assert calls == []


def test_arguments_outside_the_contract_are_refused_before_anything_runs(host):
    cli = host.cli()
    for bad in ("voices-1", GRANT.upper(), f"{GRANT}\n", "local-image-1", "../" + GRANT):
        with pytest.raises(ValueError):
            cli.reserve(bad)
        with pytest.raises(ValueError):
            cli.release(bad)
    for pid in (0, -1, os.getpid(), 2**31):
        with pytest.raises(ValueError):
            cli.bind(GRANT, pid)
    assert host.calls() == []


def test_the_runner_never_takes_a_reply_from_a_command_that_does_not_exit_or_cannot_start(tmp_path):
    script = tmp_path / "serve.py"
    script.write_text(f'print(\'{{"decision":"released","owner":"voices","grant":"{GRANT}"}}\', flush=True)\n')
    script.write_text(script.read_text() + "import os, time\nos.close(1)\ntime.sleep(60)\n")
    started = time.monotonic()
    answer = SlotCli(script, Path(sys.executable), timeout=1.0).release(GRANT)
    assert isinstance(answer, SlotUncertain) and "did not exit within 1 s" in answer.reason
    assert time.monotonic() - started < 4.0
    missing = SlotCli(script, tmp_path / "no-python").release(GRANT)
    assert isinstance(missing, SlotUncertain) and "could not be started" in missing.reason
    assert run_command([sys.executable, "-c", "print('ok')"], 5.0) == CommandResult(0, b"ok\n")
