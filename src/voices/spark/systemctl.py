"""This user's systemd manager, reached through ``systemctl --user``: the one seam to it, which tests replace.

``voices service`` installs, starts, stops and removes the service's unit through :class:`UserUnit`, and reads what
systemd knows of it. Nothing else in Voices runs ``systemctl``.
"""

import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

from voices.domain.errors import ServiceControlError
from voices.spark.unit import UNIT

TIMEOUT: Final = 120.0  # A stop waits for the service, then for the settle after it: 30 s each at most.
_SHOWN: Final = (
    "LoadState", "ActiveState", "SubState", "UnitFileState", "MainPID", "ExecMainStatus", "Result", "StatusText",
    "NRestarts",
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class Ran:
    """One ``systemctl --user`` run: its exit status (None when it could not run) and what it printed."""

    status: int | None
    out: str
    err: str


Systemctl = Callable[[Sequence[str]], Ran]


def unmask_hint(name: str = UNIT) -> str:
    return f"`systemctl --user unmask {name}` removes the mask."


def run_systemctl(arguments: Sequence[str], *, timeout: float = TIMEOUT) -> Ran:
    """Run ``systemctl --user`` with ``arguments``, bounded, with no shell."""
    if timeout <= 0:
        return Ran(None, "", "too little time was left to ask systemd")
    try:
        done = subprocess.run(
            ["systemctl", "--user", *arguments], capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        return Ran(None, "", "systemctl is not installed here")
    except subprocess.TimeoutExpired:
        return Ran(None, "", f"systemctl gave no answer within {timeout:g} s")
    except OSError as error:
        return Ran(None, "", error.strerror or str(error))
    return Ran(done.returncode, done.stdout, done.stderr.strip())


_REAL_RUN_SYSTEMCTL: Final = run_systemctl


def run_within(arguments: Sequence[str], timeout: float) -> Ran:
    """Run ``run_systemctl`` bounded by ``timeout`` when the active seam accepts it."""
    if run_systemctl is _REAL_RUN_SYSTEMCTL:
        return run_systemctl(arguments, timeout=timeout)
    return run_systemctl(arguments)


@dataclass(frozen=True, slots=True)
class UnitState:
    """What systemd knows of the unit: whether it is loaded and enabled, its active and sub state, its main process,
    how it last ended, how often it restarted, and the status text the service last gave."""

    load: str
    active: str
    sub: str
    enabled: str
    main_pid: int | None
    exit_status: int | None
    result: str
    says: str
    restarts: int | None

    def diagnosis(self, name: str = UNIT) -> str:
        hint = unmask_hint(name) if self.load == "masked" else f"Check `systemctl --user status {name}` for details."
        return f"systemd reports LoadState={self.load} and ActiveState={self.active} for {name}. {hint}"

    def restart_count(self) -> int:
        if self.restarts is None:
            raise ServiceControlError(
                f"systemd did not report a valid restart count. Check `systemctl --user show {UNIT} -p NRestarts`."
            )
        return self.restarts


class UserUnit:
    """The service's unit in this user's systemd manager; ``run`` is the seam (``run_systemctl`` by default)."""

    def __init__(self, run: Systemctl | None = None, name: str = UNIT) -> None:
        self._run = run if run is not None else run_systemctl
        self.name = name

    def show(self) -> UnitState:
        """Read the unit's state; raise :class:`ServiceControlError` when systemd cannot be asked."""
        ran = self._run(["show", self.name, f"--property={','.join(_SHOWN)}"])
        if ran.status != 0:
            raise ServiceControlError(f"systemd cannot be asked about {self.name}: {ran.err or 'no reason given'}.")
        shown = {key: value for key, _, value in (line.partition("=") for line in ran.out.splitlines())}
        for key in ("LoadState", "ActiveState"):
            if not shown.get(key, "").strip():
                raise ServiceControlError(f"systemd did not report {key}. Check `systemctl --user status {self.name}`.")
        count = shown.get("NRestarts", "")
        return UnitState(
            load=shown["LoadState"],
            active=shown["ActiveState"],
            sub=shown.get("SubState", ""),
            enabled=shown.get("UnitFileState", ""),
            main_pid=_number(shown.get("MainPID")) or None,
            exit_status=_number(shown.get("ExecMainStatus")),
            result=shown.get("Result", ""),
            says=shown.get("StatusText", ""),
            restarts=_number(count) if count.isascii() and count.isdecimal() else None,
        )

    def prepare_start(self) -> None:
        """Clear failures and establish zero restarts before asking systemd to start the unit."""
        shown = self._loaded()
        if (shown.active, shown.enabled, shown.restarts) == ("inactive", "disabled", 0):
            return  # A disabled unit can unload between commands; reset-failed does not load it.
        self.act("reset-failed")
        if self._loaded().restart_count() != 0:
            raise ServiceControlError(
                f"systemd did not clear the restart count. Check `systemctl --user status {self.name}` before starting."
            )

    def _loaded(self) -> UnitState:
        shown = self.show()
        if shown.load != "loaded":
            raise ServiceControlError(shown.diagnosis(self.name))
        return shown

    def act(self, *arguments: str) -> None:
        """Run one ``systemctl --user`` action on the unit (``daemon-reload`` takes none); raise
        :class:`ServiceControlError` with systemd's own words when it fails."""
        command = [arguments[0]] if arguments == ("daemon-reload",) else [*arguments, self.name]
        ran = self._run(command)
        if ran.status != 0:
            raise ServiceControlError(f"`systemctl --user {' '.join(command)}` failed: {ran.err or 'no reason given'}.")


def _number(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None
