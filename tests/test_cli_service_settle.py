"""``voices service settle`` from each of its two callers, ``voices service install`` while a grant is recorded, and
what ``voices service status`` says a stopped service left of the GPU.

The operator's settle runs from outside the unit and is refused while the service holds its lock; the unit's own,
``--after-stop``, runs only as the unit's control process in ``C/.control`` of the made-up tree, kills what is left in
the unit and never fails the unit. The host is the stand-in DGX host, its ``serve.py`` run as a real child; systemd
and the listener are stand-ins (``spark_cli_rig.py``).
"""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from custody_tree import BOOT
from fakes import fake_gpu_slot
from fakes.slot_host import FakeSlotHost
from spark_cli_rig import FakeSystemd, run, said

from voices.spark.custody.grant_store import GrantStore
from voices.spark.custody.settle import RECOVER
from voices.spark.grant import GrantRecord, ServiceLock, SparkState, new_grant
from voices.spark.slot_cli import Admit

INVOCATION = "0123456789abcdef0123456789abcdef"


def recorded(home: Path, host: FakeSlotHost) -> str:
    """A grant a stopped service reserved and recorded, then left."""
    state = SparkState(home / ".local/state/voices")
    state.prepare()
    record = GrantRecord(new_grant(), datetime(2026, 12, 10, 13, tzinfo=UTC), BOOT, 4000)
    assert isinstance(host.cli().reserve(record.grant), Admit)
    lock = ServiceLock.try_take(state)
    assert lock is not None
    try:
        GrantStore(state, lock).write(record)
    finally:
        lock.close()
    return record.grant


@pytest.fixture
def host(spark: FakeSystemd, tmp_path: Path) -> FakeSlotHost:
    return FakeSlotHost(tmp_path / "home")


@pytest.fixture
def control(spark: FakeSystemd, monkeypatch: pytest.MonkeyPatch) -> None:
    """This process as systemd runs the unit's ExecStopPost: its control process, alone in ``C/.control``."""
    spark.tree.cgroup(".control", os.getpid())
    spark.tree.process("self", ".control")
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    monkeypatch.setenv("INVOCATION_ID", INVOCATION)
    spark.control = (os.getpid(), INVOCATION)


def test_settle_gives_back_a_grant_a_stopped_service_left(spark: FakeSystemd, host: FakeSlotHost, tmp_path):
    grant = recorded(tmp_path / "home", host)

    status, doc = run("service", "settle")

    assert status == 0, doc
    assert doc == {"outcome": "released", "grant": grant, "cleanup": None}
    assert not (tmp_path / "home/.local/state/voices/spark/grant.json").exists()
    assert ("kill", "service") not in spark.tree.kernel.events  # The operator's settle never kills.
    assert run("service", "settle") == (0, {"outcome": "nothing_recorded", "grant": None, "cleanup": None})


def test_settle_keeps_a_grant_the_host_will_not_confirm_and_says_why(spark: FakeSystemd, host: FakeSlotHost, tmp_path):
    grant = recorded(tmp_path / "home", host)
    host.change(revision=2)

    status, doc = run("service", "settle", "--within", "6")

    assert status == 5 and doc["error"]["code"] == "grant_unsettled"
    assert grant in doc["error"]["message"] and fake_gpu_slot.OLDER_HOST in doc["error"]["message"]
    assert RECOVER in doc["error"]["message"]
    assert (tmp_path / "home/.local/state/voices/spark/grant.json").exists()


def test_settle_refuses_while_the_service_or_a_worker_it_left_holds_the_lock(spark: FakeSystemd, tmp_path):
    state = SparkState(tmp_path / "home/.local/state/voices")
    state.prepare()
    lock = ServiceLock.try_take(state)
    assert lock is not None
    try:
        status, doc = run("service", "settle")
    finally:
        lock.close()
    assert status == 2 and doc["error"]["code"] == "service_running"
    assert "`voices service stop`" in doc["error"]["message"]


def test_with_nothing_ever_run_here_settle_has_nothing_to_give_back_and_creates_nothing(spark: FakeSystemd, tmp_path):
    assert run("service", "settle") == (0, {"outcome": "nothing_recorded", "grant": None, "cleanup": None})
    assert not (tmp_path / "home/.local/state").exists()


def test_the_settle_after_a_stop_kills_what_is_left_and_gives_the_gpu_back(
    spark: FakeSystemd, host: FakeSlotHost, control: None, tmp_path
):
    assert run("service", "install")[0] == 0
    grant = recorded(tmp_path / "home", host)

    status, lines = said("service", "settle", "--after-stop")

    assert status == 0, lines
    assert lines == [f"Gave the GPU back to the DGX host (grant {grant})."]
    assert ("kill", "service") in spark.tree.kernel.events and ("kill", ".control") not in spark.tree.kernel.events
    assert run("service", "status")[1]["stopped"]["says"] == "stopped, GPU given back"


def test_the_settle_after_a_stop_that_cannot_give_the_gpu_back_keeps_it_says_why_and_never_fails_the_unit(
    spark: FakeSystemd, host: FakeSlotHost, control: None, tmp_path
):
    assert run("service", "install")[0] == 0
    grant = recorded(tmp_path / "home", host)
    host.change(revision=2)

    status, doc = run("service", "settle", "--after-stop", "--within", "6")

    assert status == 0, doc
    assert (doc["outcome"], doc["grant"], doc["recover"]) == ("kept", grant, RECOVER)
    assert fake_gpu_slot.OLDER_HOST in doc["reason"]
    status, lines = said("service", "status")
    assert lines[0] == "voices.service: stopped, grant kept"
    assert f"GPU grant: {grant} kept, because {doc['reason']}. Recover it with {RECOVER}." in lines
    stopped = run("service", "status")[1]["stopped"]
    assert (stopped["given_back"], stopped["grant"], stopped["reason"]) == (False, grant, doc["reason"])


def test_the_settle_after_a_stop_run_by_hand_is_refused_and_kills_nothing(spark: FakeSystemd, host, tmp_path):
    recorded(tmp_path / "home", host)

    status, doc = run("service", "settle", "--after-stop")

    assert status == 5 and doc["error"]["code"] == "service_control"
    assert "To settle by hand, run `voices service settle`." in doc["error"]["message"]
    assert not any(event == "kill" for event, _ in spark.tree.kernel.events)
    assert (tmp_path / "home/.local/state/voices/spark/grant.json").exists()


def test_install_refuses_and_writes_nothing_while_a_grant_is_recorded(spark: FakeSystemd, host, tmp_path):
    grant = recorded(tmp_path / "home", host)

    status, doc = run("service", "install")

    assert status == 5 and doc["error"]["code"] == "grant_unsettled"
    assert grant in doc["error"]["message"] and "`voices service settle`" in doc["error"]["message"]
    assert not spark.unit_file.exists() and spark.actions() == []
    assert run("service", "settle")[0] == 0
    assert run("service", "install")[0] == 0


def test_a_stopped_service_whose_grant_no_settle_has_given_back_yet_says_so(spark: FakeSystemd, host, tmp_path):
    assert run("service", "install")[0] == 0
    grant = recorded(tmp_path / "home", host)

    status, lines = said("service", "status")

    assert status == 0
    assert lines[0] == "voices.service: stopped, grant kept"
    assert f"GPU grant: {grant} kept, because no settle has said why yet. Recover it with {RECOVER}." in lines


def test_uninstall_refuses_while_a_grant_stays_recorded_then_removes_the_unit(spark: FakeSystemd, host, tmp_path):
    assert run("service", "install")[0] == 0
    recorded(tmp_path / "home", host)

    status, doc = run("service", "uninstall")
    assert status == 5 and doc["error"]["code"] == "grant_unsettled"
    assert spark.unit_file.is_file() and spark.actions()[-1] == "stop"

    assert run("service", "settle")[0] == 0
    status, doc = run("service", "uninstall")
    assert status == 0, doc
    assert doc["removed"] is True and not spark.unit_file.exists()
    assert spark.actions()[-3:] == ["stop", "disable", "daemon-reload"]
    assert doc["status"]["state"] == "not_installed"


def test_uninstall_clears_a_failed_unit_before_disable_on_systemd_255(spark: FakeSystemd) -> None:
    from spark_cli_rig import Shown

    assert run("service", "install")[0] == 0
    spark.now = Shown("failed", "failed", "", exit_status=78, result="exit-code")
    status, doc = run("service", "uninstall")
    assert status == 0, doc
    assert doc["removed"] is True and not spark.unit_file.exists()
    assert spark.actions()[-4:] == ["stop", "reset-failed", "disable", "daemon-reload"]
    assert doc["status"]["state"] == "not_installed"


def test_install_and_uninstall_hold_service_lock_across_unit_mutation(
    spark: FakeSystemd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voices import cli_service

    state = SparkState(tmp_path / "home/.local/state/voices")
    state.prepare()

    # Refused while another process holds the service lock.
    lock = ServiceLock.try_take(state)
    assert lock is not None
    try:
        status, doc = run("service", "install")
        assert status == 2 and doc["error"]["code"] == "service_running" and not spark.unit_file.exists()
    finally:
        lock.close()

    # ServiceLock must be held during write_unit so no concurrent GrantStore.write can interpose.
    seen_locked: list[bool] = []
    real_write = cli_service.write_unit

    def check_locked_write(path: Path, text: str) -> None:
        contender = ServiceLock.try_take(state)
        seen_locked.append(contender is None)
        if contender is not None:
            contender.close()
        real_write(path, text)

    monkeypatch.setattr(cli_service, "write_unit", check_locked_write)
    assert run("service", "install")[0] == 0 and seen_locked == [True]

    # Uninstall runs stop outside the lock, then refuses if the lock is still held (e.g. leftover worker).
    lock2 = ServiceLock.try_take(state)
    assert lock2 is not None
    try:
        status, doc = run("service", "uninstall")
        assert status == 2 and doc["error"]["code"] == "service_running"
        assert spark.unit_file.is_file() and spark.actions()[-1] == "stop"
    finally:
        lock2.close()

    # With lock free, uninstall holds the lock across disable/unlink/daemon-reload.
    uninstall_locked: list[bool] = []
    real_run = spark.run

    def check_locked_disable(arguments):
        if arguments and arguments[0] == "disable":
            contender = ServiceLock.try_take(state)
            uninstall_locked.append(contender is None)
            if contender is not None:
                contender.close()
        return real_run(arguments)

    monkeypatch.setattr("voices.spark.systemctl.run_systemctl", check_locked_disable)
    assert run("service", "uninstall")[0] == 0 and uninstall_locked == [True] and not spark.unit_file.exists()


def test_install_refuses_maintenance_cleaning_unit_state(spark: FakeSystemd) -> None:
    from spark_cli_rig import Shown

    spark.now = Shown("maintenance", "cleaning", "")
    status, doc = run("service", "install")
    assert status == 2 and doc["error"]["code"] == "service_running"
    assert "maintenance" in doc["error"]["message"] and not spark.unit_file.exists()
