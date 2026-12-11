"""``voices service ...`` as a person or a script runs it on a DGX Spark, with systemd and the listener stood in.

systemd keeps the unit's state and records every ``systemctl --user`` call; nothing runs ``systemctl``. The listener
answers apart from systemd's state, as a real one can lag behind it: after ``start`` each look at the service takes
the next :class:`Shown` of ``after_start`` (the last one stays). ``HOME`` is a temporary folder, so the unit, the
state folder and the host's ``serve.py`` are the test's own; the kernel's records of the unit's place are a made-up
tree (``custody_tree.Tree``) in which the unit holds nothing; ``service start``'s watch runs on a clock that moves
only when the watch pauses, so no test waits for real.
"""

import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from custody_tree import Tree
from typer.testing import CliRunner

from voices import cli_service
from voices.cli import app
from voices.spark import places, service_status, systemctl
from voices.spark.client import Listener

runner = CliRunner()
SERVING_WORDS = "Serving the Studio and the job queue on http://127.0.0.1:8765."
STARTING = "starting: Checking this machine, then finishing interrupted saves and recovering the job queue."
ORIGIN = "https://studio.example.com"
# Public origins that are not one exact https origin, or that systemd would read as more than one literal word:
# another directive after a line break, a specifier, a variable, a quote, an escape, a command separator.
HOSTILE = [
    f"{ORIGIN}\nExecStartPre=/bin/sh -c id", f"{ORIGIN}\rExecStartPre=/bin/true", f"{ORIGIN} --port 80",
    f"{ORIGIN}\t", f"{ORIGIN} ", "https://%h.example.com", "https://$HOME.example.com", "https://${X}.example.com",
    f"{ORIGIN};ExecStartPre=/bin/true", 'https://"studio".example.com', f"{ORIGIN}'", "https://studio\\.example.com",
    f"{ORIGIN},https://other.example.com", "https://*.example.com", "https://user:secret@studio.example.com",
    f"{ORIGIN}/studio", f"{ORIGIN}?next=1", f"{ORIGIN}#top", "http://studio.example.com", "https://Studio.Example.com",
    f"{ORIGIN}.", "https://192.168.1.10", "https://localhost", f"{ORIGIN}:443", f"{ORIGIN}:0", f"{ORIGIN}:99999", "",
    f"{ORIGIN}\x00", f"{ORIGIN} ", "https://studіo.example.com",
]  # fmt: skip


@dataclass(frozen=True, slots=True)
class Shown:
    """One look at the service: systemd's state of the unit and its status text, and whether the listener answers
    (and which public origin it admits)."""

    active: str
    sub: str
    says: str
    answers: bool = False
    restarts: int | str | None = 0  # None omits NRestarts; a string can stand for a malformed property.
    exit_status: int = 0
    result: str = "success"
    admits: str | None = None


STOPPED = Shown("inactive", "dead", "")
SERVING = Shown("active", "running", f"serving: {SERVING_WORDS}", answers=True)


@dataclass
class WatchClock:
    """``service start``'s clock: it moves only by the watch's pauses."""

    now: float = 0.0
    pauses: list[float] = field(default_factory=list)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds


class FakeSystemd:
    """This user's systemd manager and the service's listener as far as the commands see them."""

    def __init__(self, unit_file: Path, tree: Tree) -> None:
        self.unit_file = unit_file
        self.tree = tree
        self.control: tuple[int, str] | None = None  # The control process running now, and its invocation.
        self.calls: list[list[str]] = []
        self.now, self.enabled, self._unloaded = STOPPED, "disabled", False
        self.load: str | None = None  # The manager need not agree with the install path.
        self.after_start: list[Shown] = [SERVING]
        self.clock = WatchClock()
        self._script: list[Shown] = []

    def run(self, arguments: Sequence[str]) -> systemctl.Ran:
        words = list(arguments)
        self.calls.append(words)
        if words[0] == "show":
            if self._script:
                self.now = self._script.pop(0) if len(self._script) > 1 else self._script[0]
            now = self.now
            shown = {
                "LoadState": self.load or ("loaded" if self.unit_file.is_file() else "not-found"),
                "ActiveState": now.active,
                "SubState": now.sub, "UnitFileState": self.enabled,
                "MainPID": "4242" if now.active == "active" else "0", "ExecMainStatus": str(now.exit_status),
                "Result": now.result, "StatusText": now.says, "NRestarts": str(now.restarts),
                "ControlPID": str(self.control[0] if self.control else 0),
                "InvocationID": self.control[1] if self.control else "",
            }  # fmt: skip
            asked = next(word for word in words if word.startswith("--property=")).removeprefix("--property=")
            shown = {key: shown[key] for key in asked.split(",") if key != "NRestarts" or now.restarts is not None}
            return systemctl.Ran(0, "".join(f"{key}={value}\n" for key, value in shown.items()), "")
        if words[0] == "start":
            self._unloaded = False
            self._script = list(self.after_start)
        elif words[0] == "stop":
            if self.now.active != "failed":
                self._script, self.now = [], STOPPED
        elif words[0] == "enable":
            self.enabled, self._unloaded = "enabled", False
        elif words[0] == "disable":
            self.enabled = "disabled"
            if self.now.active == "inactive":
                self._unloaded = True  # systemd 255 unloads a cleanly stopped unit on disable.
        elif words[0] == "daemon-reload":
            self._unloaded = False
        elif words[0] == "reset-failed":
            if self._unloaded:
                return systemctl.Ran(
                    5, "", "Failed to reset failed state of unit voices.service: Unit voices.service not loaded."
                )
            if self.now.active == "failed":
                self.now = STOPPED
            elif isinstance(self.now.restarts, int):
                self.now = replace(self.now, restarts=0)
        return systemctl.Ran(0, "", "")

    def listener(self, port: int) -> Listener:
        up = self.now.answers
        return Listener(f"http://127.0.0.1:{port}", up, "0.5.0" if up else None, None, self.now.admits if up else None)

    def actions(self) -> list[str]:
        return [call[0] for call in self.calls if call[0] != "show"]

    def looks(self) -> int:
        return sum(call[0] == "show" for call in self.calls)


def spark_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeSystemd:
    """A DGX Spark home under ``tmp_path/home``, its stand-in systemd and listener, and lingering on."""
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
    systemd = FakeSystemd(home / ".config/systemd/user/voices.service", Tree(tmp_path))
    monkeypatch.setattr(cli_service, "_kernel", lambda: systemd.tree.kernel)
    monkeypatch.setattr(systemctl, "run_systemctl", systemd.run)
    monkeypatch.setattr(service_status, "probe", systemd.listener)
    monkeypatch.setattr(service_status, "lingering", lambda: True)
    monkeypatch.setattr(cli_service, "_monotonic", systemd.clock.monotonic)
    monkeypatch.setattr(cli_service, "_sleep", systemd.clock.sleep)
    monkeypatch.setattr(places, "PYTHON", Path(sys.executable))  # Runs the stand-in host's serve.py.
    return systemd


def run(*arguments: str) -> tuple[int, Any]:
    """Run one command in JSON mode: its exit status and its one document."""
    result = runner.invoke(app, ["--json", *arguments])
    return result.exit_code, json.loads(result.stdout)


def said(*arguments: str) -> tuple[int, list[str]]:
    """Run one command as a person does: its exit status and its lines."""
    result = runner.invoke(app, list(arguments))
    return result.exit_code, result.stdout.splitlines()
