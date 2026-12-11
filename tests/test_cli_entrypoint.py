"""Exercise the console boundary rather than bypassing it with CliRunner."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import typer

from voices import cli_entrypoint


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", "from voices.cli_entrypoint import main; main()", *arguments],
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--not-an-option"], "No such option"),
        (["ui", "--port", "not-a-number"], "valid integer"),
        (["show", "--not-an-option"], "No such option"),
        (["--compute", "dgx", "languages"], "No such option"),
    ],
)
def test_json_usage_failures_have_one_envelope_and_no_traceback(arguments: list[str], message: str):
    result = _run("--json", *arguments)

    assert result.returncode == 2
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert set(payload) == {"error"}
    assert payload["error"]["code"] == "invalid_input"
    assert payload["error"]["exit_code"] == 2
    assert message in payload["error"]["message"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["show"], "Missing argument"),
        (["status"], "No such command"),
        (["--not-an-option"], "No such option"),
    ],
)
def test_human_usage_failures_keep_native_rich_errors(arguments: list[str], message: str):
    result = _run(*arguments)

    assert result.returncode == 2
    assert result.stdout == ""
    assert "Usage:" in result.stderr
    assert "╭─" in result.stderr
    assert message in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("arguments", [["--help"], ["--json", "--help"]])
def test_help_exits_successfully_without_traceback(arguments: list[str]):
    result = _run(*arguments)

    assert result.returncode == 0
    assert "Usage:" in result.stdout
    assert result.stderr == ""


def test_json_success_remains_machine_readable():
    result = _run("--json", "languages")

    assert result.returncode == 0
    assert result.stderr == ""
    assert isinstance(json.loads(result.stdout), dict)


def _spark_entrypoint() -> None:
    """Run the actual entry point in a child with the test home, manager and listener."""
    from dataclasses import replace

    from spark_cli_rig import SERVING, Shown, run, spark_home

    spark = spark_home(pytest.MonkeyPatch(), Path(sys.argv.pop(1)))
    case = sys.argv.pop(1)
    if case == "manager-only":
        spark.now = SERVING
    elif case == "manager-only-failed":
        spark.now = Shown("failed", "failed", "", exit_status=1, result="exit-code")
    else:
        assert run("service", "install")[0] == 0
        if case == "disabled":
            spark.run(["disable"])
        else:
            assert case == "missing-count"
            spark.after_start = [replace(SERVING, restarts=None)]
    cli_entrypoint.main()


@pytest.mark.parametrize(
    ("case", "command", "code", "reason"),
    [
        ("disabled", "start", 0, None),
        ("missing-count", "start", 5, "service_control"),
        ("manager-only", "uninstall", 2, "service_running"),
        ("manager-only-failed", "uninstall", 5, "service_control"),
    ],
)
def test_spark_service_process_exit_and_single_document(tmp_path: Path, case, command, code, reason):
    script = "from test_cli_entrypoint import _spark_entrypoint; _spark_entrypoint()"
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), case, "--json", "service", command],
        cwd=Path(__file__).parent,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    assert result.stderr == ""
    doc = json.loads(result.stdout)
    if reason is None:
        assert doc["status"]["state"] == "serving" and doc["status"]["systemd"]["restarts"] == 0
    else:
        assert doc["error"]["code"] == reason and doc["error"]["exit_code"] == code


@pytest.mark.parametrize("exit_code", [0, 7, 130])
def test_json_entrypoint_preserves_explicit_typer_exit(monkeypatch: pytest.MonkeyPatch, exit_code: int):
    test_app = typer.Typer(invoke_without_command=True)

    @test_app.callback()
    def stop(json_output: bool = typer.Option(False, "--json")) -> None:
        assert json_output
        raise typer.Exit(exit_code)

    monkeypatch.setattr(cli_entrypoint, "app", test_app)
    monkeypatch.setattr(sys, "argv", ["voices", "--json"])

    with pytest.raises(SystemExit) as error:
        cli_entrypoint.main()

    assert error.value.code == exit_code
