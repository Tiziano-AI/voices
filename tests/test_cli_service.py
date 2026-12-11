"""``voices serve``, ``voices service ...`` and ``voices release`` as a person or a script runs them on a DGX Spark.

systemd and the listener are stand-ins and ``HOME`` is a temporary folder (``spark_cli_rig.py``); ``release`` talks
to a fake transport. ``test_cli_service_watch.py`` covers how ``service start`` watches the service come up, and
the public origin; ``test_cli_service_settle.py`` the settles, and what a stopped service left of the GPU.
"""

import os
from pathlib import Path

import httpx
import pytest
from spark_cli_rig import SERVING, SERVING_WORDS, FakeSystemd, Shown, run, runner, said

import voices
from voices import cli_service
from voices.cli import app
from voices.runtime_identity import source_sha256
from voices.spark.client import ServiceClient
from voices.spark.service import SETTLING
from voices.spark.service_status import inspect_unit


def test_install_writes_the_unit_for_this_voices_reloads_systemd_and_enables_it(spark: FakeSystemd, tmp_path):
    status, doc = run("service", "install")

    assert status == 0, doc
    text = spark.unit_file.read_text()
    assert f"ExecStart={tmp_path}/tool/bin/voices serve\n" in text
    assert f"ExecStopPost=-{tmp_path}/tool/bin/voices service settle --after-stop --within 25\n" in text
    assert spark.actions() == ["daemon-reload", "enable"]
    assert doc["unit_file"] == str(spark.unit_file) and doc["exec_start"] == f"{tmp_path}/tool/bin/voices serve"
    assert doc["status"]["state"] == "stopped" and doc["status"]["unit_file"]["installed"] is True


def test_start_clears_a_failed_start_first_and_reports_the_service_serving(spark: FakeSystemd):
    assert run("service", "install")[0] == 0

    status, doc = run("service", "start")

    assert status == 0, doc
    assert spark.actions()[-2:] == ["reset-failed", "start"]
    assert doc["status"]["state"] == "serving"
    assert doc["status"]["says"] == SERVING_WORDS
    assert doc["status"]["listener"]["answering"] is True


def test_while_the_service_settles_before_it_serves_status_says_so(spark: FakeSystemd):
    assert run("service", "install")[0] == 0
    spark.after_start = [Shown("activating", "start", f"settling: {SETTLING}")]
    spark.run(["start"])

    status, doc = run("service", "status")
    human = runner.invoke(app, ["service", "status"])

    assert status == 0 and doc["state"] == "settling" and doc["says"] == SETTLING
    assert doc["stopped"] is None
    assert human.exit_code == 0
    assert human.stdout.splitlines()[0] == f"voices.service: settling. {SETTLING}"


def test_a_start_the_service_refuses_is_an_error_naming_the_journal(spark: FakeSystemd):
    assert run("service", "install")[0] == 0
    spark.after_start = [
        Shown("failed", "failed", "refused: FFmpeg is not on this service's PATH.", exit_status=78, result="exit-code")
    ]

    status, doc = run("service", "start")

    assert status == 5
    assert doc["error"]["code"] == "service_control"
    assert "refused to start (exit status 78)" in doc["error"]["message"]
    assert "journalctl --user -u voices.service" in doc["error"]["message"]


def test_notify_start_failure_surfaces_service_status_text(spark: FakeSystemd, monkeypatch):
    from voices.spark import systemctl

    assert run("service", "install")[0] == 0
    spark.after_start = [
        Shown("failed", "failed", "refused: FFmpeg is not on this service's PATH.", exit_status=78, result="exit-code")
    ]
    real_run = spark.run

    def notify_fail(arguments):
        ran = real_run(arguments)
        if arguments and arguments[0] == "start":
            return systemctl.Ran(
                1, "", "Job for voices.service failed because the control process exited with error code."
            )
        return ran

    monkeypatch.setattr(systemctl, "run_systemctl", notify_fail)
    status, doc = run("service", "start")
    assert status == 5 and doc["error"]["code"] == "service_control"
    assert "FFmpeg is not on this service's PATH." in doc["error"]["message"]
    assert "refused to start (exit status 78)" in doc["error"]["message"]


def test_start_and_stop_refuse_until_the_unit_is_installed(spark: FakeSystemd):
    for command in ("start", "stop"):
        status, doc = run("service", command)
        assert status == 5 and "`voices service install`" in doc["error"]["message"]
    assert spark.actions() == []


@pytest.mark.parametrize("load", ["masked", "bad-setting", "not-found"])
@pytest.mark.parametrize("after_reset", [False, True])
def test_start_refuses_an_unusable_load_state_before_its_next_action(spark, monkeypatch, load, after_reset):
    assert run("service", "install")[0] == 0
    before = spark.actions()
    if not after_reset:
        spark.load = load

    def manager(arguments):
        ran = spark.run(arguments)
        if arguments[0] == "reset-failed":
            spark.load = load
        return ran

    monkeypatch.setattr("voices.spark.systemctl.run_systemctl", manager)
    code, doc = run("service", "start")
    assert code == 5 and doc["error"]["code"] == "service_control"
    assert f"LoadState={load}" in doc["error"]["message"]
    if load == "masked":
        assert "systemctl --user unmask voices.service" in doc["error"]["message"]
    assert spark.actions() == before + (["reset-failed"] if after_reset else [])


@pytest.mark.parametrize("command", ["install", "start", "stop", "status", "uninstall"])
def test_dev_null_mask_is_named_and_left_in_place(spark, command):
    spark.unit_file.parent.mkdir(parents=True)
    spark.unit_file.symlink_to("/dev/null")
    spark.load = spark.enabled = "masked"

    code, doc = run("service", command)
    if command == "status":
        assert code == 0 and doc["state"] == "unknown"
        assert "systemctl --user unmask voices.service" in doc["systemd_problem"]
        message = "\n".join(said("service", "status")[1])
        assert "/dev/null" in message
    else:
        assert code == 5 and doc["error"]["code"] == "service_control"
        message = doc["error"]["message"]
    assert "masked" in message and "systemctl --user unmask voices.service" in message
    assert not any(words in message.lower() for words in ("not installed", "no unit file", "none found"))
    assert spark.unit_file.readlink() == Path("/dev/null") and spark.actions() == []


@pytest.mark.parametrize("kind", ["directory", "symbolic link", "FIFO"])
def test_nonregular_unit_entry_is_described_without_opening_or_removing_it(spark, kind):
    path = spark.unit_file
    path.parent.mkdir(parents=True)
    if kind == "directory":
        path.mkdir()
    elif kind == "symbolic link":
        path.symlink_to("missing-target")
    else:
        os.mkfifo(path)

    for command in ("install", "start", "stop"):
        code, doc = run("service", command)
        assert code == 5 and kind in doc["error"]["message"] and str(path) in doc["error"]["message"]
    for command in ("status", "uninstall"):
        code, lines = said("service", command)
        assert code == 0 and any(kind in line and str(path) in line for line in lines)
    assert path.exists(follow_symlinks=False) and spark.actions() == []


@pytest.mark.parametrize("command", ["start", "stop"])
def test_active_service_without_unit_file_points_to_status(spark, command):
    spark.now = SERVING
    code, doc = run("service", command)
    message = doc["error"]["message"]
    assert code == 5 and doc["error"]["code"] == "service_control"
    assert f"No unit file at {spark.unit_file}" in message and "`voices service status`" in message
    assert "not installed" not in message and spark.actions() == []


@pytest.mark.parametrize("command", ["install", "start", "stop", "status", "uninstall"])
def test_link_to_a_loaded_unit_is_not_a_voices_installation(spark, tmp_path, command):
    target = tmp_path / "external.service"
    text = "ExecStart=/other/voices serve --public-origin https://other.example.com\n"
    target.write_text(text)
    path = spark.unit_file
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    spark.load = "loaded"

    code, doc = run("service", command)

    assert spark.actions() == []
    assert path.readlink() == target and target.read_text() == text
    assert not (tmp_path / "home/.local/state/voices").exists()
    if command == "status":
        assert code == 0 and doc["state"] == "stopped"
        assert doc["unit_file"]["installed"] is False and doc["public_origin"]["unit"] is None
        assert "symbolic link" in doc["unit_file"]["problem"]
        assert any("symbolic link" in line for line in said("service", command)[1])
    else:
        assert code == 5 and doc["error"]["code"] == "service_control"
        assert "symbolic link" in doc["error"]["message"]


@pytest.mark.parametrize("after", ["stop", "disable"])
@pytest.mark.parametrize("link", [False, True])
def test_uninstall_does_not_remove_a_replacement_while_waiting_for_systemd(spark, monkeypatch, after, link):
    assert run("service", "install")[0] == 0
    path = spark.unit_file
    original = path.with_suffix(".original")

    def manager(arguments):
        ran = spark.run(arguments)
        if arguments[0] == after:
            path.rename(original)
            if link:
                path.symlink_to(original)
            else:
                path.write_bytes(original.read_bytes())
        return ran

    monkeypatch.setattr("voices.spark.systemctl.run_systemctl", manager)
    code, doc = run("service", "uninstall")

    assert code == 5 and doc["error"]["code"] == "service_control"
    assert spark.actions()[-1] == after and path.is_symlink() == link and path.read_bytes() == original.read_bytes()


def test_origin_is_not_read_through_a_link_substituted_after_inspection(tmp_path):
    path = tmp_path / "voices.service"
    path.write_text("ExecStart=/bin/voices serve --public-origin https://studio.example.com\n")
    entry = inspect_unit(path)
    assert entry.origin() == "https://studio.example.com"
    original = path.rename(tmp_path / "original")
    path.symlink_to(original)
    assert entry.origin() is None


def test_stop_stops_the_unit_and_says_whether_a_grant_stays_recorded(spark: FakeSystemd):
    assert run("service", "install")[0] == 0
    spark.run(["start"])

    status, doc = run("service", "stop")

    assert status == 0
    assert spark.actions()[-1] == "stop"
    assert doc["status"]["state"] == "stopped" and doc["status"]["grant"]["recorded"] is False
    assert doc["status"]["stopped"] == {
        "given_back": True, "grant": None, "reason": None, "says": "stopped, GPU given back", "recover": None,
    }  # fmt: skip


def view() -> dict[str, object]:
    queue = {"waiting": 0, "running": 0, "ended": 1, "stalled": None, "cancels_held": 0, "problems": []}
    return {
        "home": "spark", "version": voices.__version__, "source_sha256": source_sha256(Path(voices.__file__).parent),
        "library": "/home/v/.voices", "outputs": "/home/v/.local/share/voices/outputs", "queue": queue,
    }  # fmt: skip


def test_release_asks_the_running_service_to_let_the_gpu_go(spark: FakeSystemd, monkeypatch):
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.method} {request.url}")
        return httpx.Response(200, json=view())

    monkeypatch.setattr(cli_service, "ServiceClient", lambda: ServiceClient(transport=httpx.MockTransport(answer)))

    status, doc = run("release")
    human = runner.invoke(app, ["release"])

    assert status == 0 and doc["asked"] is True and doc["service"]["home"] == "spark"
    assert asked[:2] == [
        "GET http://127.0.0.1:8765/api/service",
        "POST http://127.0.0.1:8765/api/service/release",
    ]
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
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.method} {request.url}")
        return httpx.Response(200, json=mac)

    monkeypatch.setattr(cli_service, "ServiceClient", lambda: ServiceClient(transport=httpx.MockTransport(answer)))

    status, doc = run("release")

    assert status == 5 and "not this home" in doc["error"]["message"]
    assert asked == ["GET http://127.0.0.1:8765/api/service"]


@pytest.mark.parametrize(
    "command", [["serve"], ["release"], ["service", "install"], ["service", "status"], ["service", "settle"]]
)
def test_on_the_mac_each_refuses_and_names_the_macs_own_studio(monkeypatch, command):
    monkeypatch.setattr(cli_service, "current_home", lambda: "mac")
    status, doc = run(*command)
    assert status == (78 if command == ["serve"] else 2) and doc["error"]["code"] == "wrong_home"  # serve: the unit's.
    assert "`voices ui`" in doc["error"]["message"]


def test_serve_runs_no_json_mode_and_ui_on_the_spark_names_the_service(spark: FakeSystemd, monkeypatch):
    status, doc = run("serve")
    assert status == 2 and doc["error"]["code"] == "invalid_input"
    monkeypatch.setattr("voices.cli_diagnostics.current_home", lambda: "spark")
    status, doc = run("ui", "--no-open")
    assert status == 2 and "`voices service start`" in doc["error"]["message"]
