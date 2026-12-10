"""``voices serve``, ``voices service ...`` and ``voices release`` as a person or a script runs them on a DGX Spark.

systemd is a stand-in that keeps the unit's state and records every ``systemctl --user`` call; nothing here runs
``systemctl``. ``HOME`` is a temporary folder, so the unit, the state folder and the host's ``serve.py`` are the
test's own; the listener is a stand-in too, and ``release`` talks to a fake transport.
"""

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes.slot_host import FakeSlotHost
from typer.testing import CliRunner

from voices import cli_service
from voices.cli import app
from voices.spark import places, service_status, systemctl
from voices.spark.client import Listener, ServiceClient
from voices.spark.grant import Grants, ServiceLock, SparkState

runner = CliRunner()
BOOT = "0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
SERVING = "serving: Serving the Studio and the job queue on http://127.0.0.1:8765."


class FakeSystemd:
    """This user's systemd manager as far as the commands see it: one unit's state, and every call made."""

    def __init__(self, unit_file: Path) -> None:
        self.unit_file = unit_file
        self.calls: list[list[str]] = []
        self.active, self.sub, self.result, self.exit_status = "inactive", "dead", "success", 0
        self.says, self.enabled, self.started_as = "", "disabled", ("active", "running", SERVING)

    def run(self, arguments: Sequence[str]) -> systemctl.Ran:
        words = list(arguments)
        self.calls.append(words)
        if words[0] == "show":
            load = "loaded" if self.unit_file.is_file() else "not-found"
            shown = {
                "LoadState": load, "ActiveState": self.active, "SubState": self.sub, "UnitFileState": self.enabled,
                "MainPID": "4242" if self.active == "active" else "0", "ExecMainStatus": str(self.exit_status),
                "Result": self.result, "StatusText": self.says, "NRestarts": "0",
            }  # fmt: skip
            return systemctl.Ran(0, "".join(f"{key}={value}\n" for key, value in shown.items()), "")
        if words[0] == "start":
            self.active, self.sub, self.says = self.started_as
        elif words[0] == "stop":
            self.active, self.sub, self.says = "inactive", "dead", ""
        elif words[0] in ("enable", "disable"):
            self.enabled = f"{words[0]}d"
        return systemctl.Ran(0, "", "")

    def actions(self) -> list[str]:
        return [call[0] for call in self.calls if call[0] != "show"]


@pytest.fixture
def spark(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeSystemd:
    """A DGX Spark home under ``tmp_path/home``, its stand-in systemd, an absent listener and lingering on."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("VOICES_LIBRARY", raising=False)
    monkeypatch.setattr(cli_service, "current_home", lambda: "spark")
    voices = tmp_path / "tool" / "bin" / "voices"
    voices.parent.mkdir(parents=True)
    voices.write_text("#!/bin/sh\n")
    monkeypatch.setattr(cli_service, "voices_executable", lambda: voices)
    systemd = FakeSystemd(home / ".config/systemd/user/voices.service")
    monkeypatch.setattr(systemctl, "run_systemctl", systemd.run)
    monkeypatch.setattr(service_status, "probe", lambda port: answering(port, systemd.active == "active"))
    monkeypatch.setattr(service_status, "lingering", lambda: True)
    monkeypatch.setattr(places, "PYTHON", Path(sys.executable))  # Runs the stand-in host's serve.py.
    return systemd


def answering(port: int, up: bool) -> Listener:
    return Listener(f"http://127.0.0.1:{port}", up, "0.5.0" if up else None, None)


def run(*arguments: str) -> tuple[int, Any]:
    result = runner.invoke(app, ["--json", *arguments])
    return result.exit_code, json.loads(result.stdout)


def test_install_writes_the_unit_for_this_voices_reloads_systemd_and_enables_it(spark: FakeSystemd, tmp_path):
    status, doc = run("service", "install")

    assert status == 0, doc
    text = spark.unit_file.read_text()
    assert f"ExecStart={tmp_path}/tool/bin/voices serve\n" in text
    assert f"ExecStopPost=-{tmp_path}/tool/bin/voices service settle --within 25\n" in text
    assert spark.actions() == ["daemon-reload", "enable"]
    assert doc["unit_file"] == str(spark.unit_file) and doc["exec_start"] == f"{tmp_path}/tool/bin/voices serve"
    assert doc["status"]["state"] == "stopped" and doc["status"]["unit_file"]["installed"] is True


def test_start_clears_a_failed_start_first_and_reports_the_service_serving(spark: FakeSystemd):
    assert run("service", "install")[0] == 0

    status, doc = run("service", "start")

    assert status == 0, doc
    assert spark.actions()[-2:] == ["reset-failed", "start"]
    assert doc["status"]["state"] == "serving"
    assert doc["status"]["says"] == "Serving the Studio and the job queue on http://127.0.0.1:8765."
    assert doc["status"]["listener"]["answering"] is True


def test_while_the_service_settles_status_says_so_in_the_hosts_words(spark: FakeSystemd):
    assert run("service", "install")[0] == 0
    words = "Waiting for the DGX host to take back the GPU. The DGX host says: The shared LLM is restoring."
    spark.started_as = ("active", "running", f"settling: {words}")
    spark.run(["start"])

    status, doc = run("service", "status")
    human = runner.invoke(app, ["service", "status"])

    assert status == 0 and doc["state"] == "settling" and doc["says"] == words
    assert human.exit_code == 0
    assert human.stdout.splitlines()[0] == f"voices.service: settling. {words}"


def test_a_start_the_service_refuses_is_an_error_naming_the_journal(spark: FakeSystemd):
    assert run("service", "install")[0] == 0
    spark.started_as = ("failed", "failed", "refused: FFmpeg is not on this service's PATH.")
    spark.exit_status, spark.result = 78, "exit-code"

    status, doc = run("service", "start")

    assert status == 5
    assert doc["error"]["code"] == "service_control"
    assert "refused to start (exit status 78)" in doc["error"]["message"]
    assert "journalctl --user -u voices.service" in doc["error"]["message"]


def test_start_and_stop_refuse_until_the_unit_is_installed(spark: FakeSystemd):
    for command in ("start", "stop"):
        status, doc = run("service", command)
        assert status == 5 and "`voices service install`" in doc["error"]["message"]
    assert spark.actions() == []


def test_stop_stops_the_unit_and_says_whether_a_grant_stays_recorded(spark: FakeSystemd):
    assert run("service", "install")[0] == 0
    spark.run(["start"])

    status, doc = run("service", "stop")

    assert status == 0
    assert spark.actions()[-1] == "stop"
    assert doc["status"]["state"] == "stopped" and doc["status"]["grant"]["recorded"] is False


def recorded(home: Path, host: FakeSlotHost) -> str:
    state = SparkState(home / ".local/state/voices")
    state.prepare()
    lock = ServiceLock.try_take(state)
    assert lock is not None
    try:
        return Grants(state, lock, host.cli(), boot_id=lambda: BOOT).record().grant
    finally:
        lock.close()


def test_settle_gives_back_a_grant_a_stopped_service_left(spark: FakeSystemd, tmp_path):
    home = tmp_path / "home"
    host = FakeSlotHost(home)
    grant = recorded(home, host)

    status, doc = run("service", "settle", "--within", "1")

    assert status == 0, doc
    assert doc == {"outcome": "released", "grant": grant}
    assert not (home / ".local/state/voices/spark/grant.json").exists()
    assert run("service", "settle") == (0, {"outcome": "nothing_recorded", "grant": None})


def test_settle_keeps_a_grant_the_host_will_not_confirm_and_says_why(spark: FakeSystemd, tmp_path):
    home = tmp_path / "home"
    host = FakeSlotHost(home)
    recorded(home, host)
    host.change(revision=2)

    status, doc = run("service", "settle", "--within", "0")

    assert status == 5 and doc["error"]["code"] == "grant_unsettled"
    assert "The DGX host says:" in doc["error"]["message"]
    assert (home / ".local/state/voices/spark/grant.json").exists()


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


def test_with_nothing_ever_run_here_settle_has_nothing_to_give_back_and_creates_nothing(spark: FakeSystemd, tmp_path):
    assert run("service", "settle") == (0, {"outcome": "nothing_recorded", "grant": None})
    assert not (tmp_path / "home/.local/state").exists()


def test_uninstall_refuses_while_a_grant_stays_recorded_then_removes_the_unit(spark: FakeSystemd, tmp_path):
    home = tmp_path / "home"
    host = FakeSlotHost(home)
    recorded(home, host)
    assert run("service", "install")[0] == 0

    status, doc = run("service", "uninstall")
    assert status == 5 and doc["error"]["code"] == "grant_unsettled"
    assert spark.unit_file.is_file() and spark.actions()[-1] == "stop"

    assert run("service", "settle", "--within", "1")[0] == 0
    status, doc = run("service", "uninstall")
    assert status == 0, doc
    assert doc["removed"] is True and not spark.unit_file.exists()
    assert spark.actions()[-4:] == ["stop", "disable", "reset-failed", "daemon-reload"]
    assert doc["status"]["state"] == "not_installed"


def view() -> dict[str, object]:
    queue = {"waiting": 0, "running": 0, "ended": 1, "stalled": None, "cancels_held": 0, "problems": []}
    return {"home": "spark", "version": "0.5.0", "source_sha256": "0" * 64, "library": "/home/v/.voices",
            "outputs": "/home/v/.local/share/voices/outputs", "queue": queue}  # fmt: skip


def test_release_asks_the_running_service_to_let_the_gpu_go(spark: FakeSystemd, monkeypatch):
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.method} {request.url}")
        return httpx.Response(200, json=view())

    monkeypatch.setattr(cli_service, "ServiceClient", lambda: ServiceClient(transport=httpx.MockTransport(answer)))

    status, doc = run("release")
    human = runner.invoke(app, ["release"])

    assert status == 0 and doc["asked"] is True and doc["service"]["home"] == "spark"
    assert asked[0] == "POST http://127.0.0.1:8765/api/service/release"
    assert "let the GPU go" in human.stdout


def test_release_with_no_service_running_names_the_command_that_starts_it(spark: FakeSystemd, monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    monkeypatch.setattr(cli_service, "ServiceClient", lambda: ServiceClient(transport=httpx.MockTransport(refuse)))

    status, doc = run("release")

    assert status == 3 and doc["error"]["code"] == "service_not_running"
    assert "`voices service start`" in doc["error"]["message"]


def test_a_mac_studio_answering_there_is_not_taken_for_the_service(spark: FakeSystemd, monkeypatch):
    mac = {**view(), "home": "mac"}
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=mac))
    monkeypatch.setattr(cli_service, "ServiceClient", lambda: ServiceClient(transport=transport))

    status, doc = run("release")

    assert status == 5 and "not this home" in doc["error"]["message"]


@pytest.mark.parametrize(
    "command", [["serve"], ["release"], ["service", "install"], ["service", "status"], ["service", "settle"]]
)
def test_on_the_mac_each_refuses_and_names_the_macs_own_studio(monkeypatch, command):
    monkeypatch.setattr(cli_service, "current_home", lambda: "mac")
    status, doc = run(*command)
    assert status == 2 and doc["error"]["code"] == "wrong_home"
    assert "`voices ui`" in doc["error"]["message"]


def test_serve_runs_no_json_mode_and_ui_on_the_spark_names_the_service(spark: FakeSystemd, monkeypatch):
    status, doc = run("serve")
    assert status == 2 and doc["error"]["code"] == "invalid_input"
    monkeypatch.setattr("voices.cli_diagnostics.current_home", lambda: "spark")
    status, doc = run("ui", "--no-open")
    assert status == 2 and "`voices service start`" in doc["error"]["message"]
