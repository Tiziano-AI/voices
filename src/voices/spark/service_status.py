"""What ``voices service status`` and doctor say about the DGX Spark service.

Five sources, each read once and never changed: systemd's view of the unit, with the status text the service last
gave it (``<stage>: <words>``, which :func:`status_line` writes); whether the listener answers, and which public
origin it admits; the public origin the installed unit names; whether a GPU grant is recorded and how the last settle
left it (both read without the service lock); and whether this user's manager lingers, which keeps the service up
while nobody is logged in. It says ``serving`` only while the listener answers, and a service that is not running is
in one of two states: stopped with the GPU given back, or stopped with its grant kept, why, and what recovers it. No
GPU-slot command runs. ``docs/spark-service.md`` owns this.
"""

import os
import pwd
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, get_args

from voices.domain.errors import EXIT_REFUSED, ServiceControlError, VoicesError
from voices.spark.client import Listener, probe
from voices.spark.custody.grant_store import last_settle
from voices.spark.custody.settle import RECOVER, Stopped, stopped
from voices.spark.grant import GrantRecord, SparkState, peek
from voices.spark.places import SparkPlaces
from voices.spark.systemctl import UnitState, UserUnit, unmask_hint
from voices.spark.unit import UNIT, named_origin, unit_path

Stage = Literal["settling", "starting", "serving", "stopping", "refused"]
State = Literal[
    "not_installed", "stopped", "starting", "settling", "serving", "not_answering", "stopping", "restarting", "failed",
    "unknown",
]  # fmt: skip
LINGER: Final = Path("/var/lib/systemd/linger")
_STAGES: Final[dict[str, Stage]] = {stage: stage for stage in get_args(Stage)}
_WORDS: Final[dict[State, str]] = {"not_installed": "not installed", "not_answering": "running but not answering"}
_JOURNAL: Final = f"`journalctl --user -u {UNIT}` says why."
_ENTRY_KINDS: Final = {
    stat.S_IFDIR: "a directory", stat.S_IFIFO: "a FIFO", stat.S_IFSOCK: "a socket",
    stat.S_IFBLK: "a block device", stat.S_IFCHR: "a character device",
}  # fmt: skip


def status_line(stage: Stage, text: str) -> str:
    """The one line the service gives systemd and its journal for a stage of its life."""
    return f"{stage}: {' '.join(text.split())}"


def stage_of(line: str) -> tuple[Stage | None, str]:
    """Split a status line back into its stage, when it names one, and its words."""
    head, separator, words = line.partition(": ")
    stage = _STAGES.get(head) if separator else None
    return (stage, words) if stage is not None else (None, line)


def lingering(folder: Path = LINGER) -> bool | None:
    """Whether this user's systemd manager outlives their logins and starts at boot; None off systemd."""
    if not folder.parent.is_dir():
        return None
    return (folder / pwd.getpwuid(os.getuid()).pw_name).exists()


@dataclass(frozen=True, slots=True)
class UnitFile:
    """The install entry itself, independent of what systemd may have loaded."""

    path: Path
    info: os.stat_result | None = None  # Only this user's regular file.
    problem: str | None = None

    def _matches(self, other: os.stat_result | None) -> bool:
        if self.info is None or other is None:
            return self.info is other
        return os.path.samestat(self.info, other) and self.info.st_ctime_ns == other.st_ctime_ns

    def origin(self) -> str | None:
        """Read only the file inspected, even if a link or FIFO replaced it before open."""
        if self.info is None:
            return None
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, encoding="utf-8") as file:
                if self._matches(os.fstat(fd)):
                    return named_origin(file.read())
        except OSError, UnicodeDecodeError:
            return None
        return None

    def require_unchanged(self) -> None:
        """Recheck after waiting for systemd or the service lock, before acting on the earlier observation."""
        current = inspect_unit(self.path)
        if current.problem or not self._matches(current.info):
            reason = current.problem or f"{self.path} changed."
            raise ServiceControlError(f"{reason} Check `voices service status` before continuing.")


def inspect_unit(path: Path, *, mask_hint: bool = True) -> UnitFile:
    """Classify without opening the entry or following a link, including a link to a valid unit."""
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            if info.st_uid == os.getuid():
                return UnitFile(path, info)
            kind = "another user's file"
        elif stat.S_ISLNK(info.st_mode):
            target = path.readlink()
            if target == Path("/dev/null"):
                mask = f"{UNIT} is masked: {path} links to /dev/null."
                return UnitFile(path, problem=mask + (f" {unmask_hint()}" if mask_hint else ""))
            kind = f"a symbolic link to {target}"
        else:
            kind = _ENTRY_KINDS.get(stat.S_IFMT(info.st_mode), "not a regular unit file")
    except FileNotFoundError:
        return UnitFile(path)
    except OSError as error:
        return UnitFile(path, problem=f"Cannot inspect {path}: {error.strerror or error}.")
    return UnitFile(path, problem=f"{path} is {kind}.")


@dataclass(frozen=True, slots=True)
class ServiceStatus:
    """The service as found: a ``state`` word, the service's own last words, and each source's reading."""

    state: State
    says: str | None
    unit_path: Path
    installed: bool
    unit: UnitState | None
    systemd_problem: str | None
    listener: Listener
    grant: GrantRecord | None
    grant_problem: str | None
    linger: bool | None
    unit_origin: str | None = None
    stopped: Stopped | None = None  # How the GPU stands, once the service is stopped or failed.
    unit_file_problem: str | None = None

    @property
    def admitted_origin(self) -> str | None:
        """The public origin the answering listener admits; None when it admits none or does not answer."""
        return self.listener.public_origin if self.listener.answering else None

    def document(self) -> dict[str, object]:
        unit = self.unit
        return {
            "unit": UNIT,
            "state": self.state,
            "says": self.says,
            "unit_file": {"path": str(self.unit_path), "installed": self.installed, "problem": self.unit_file_problem},
            "public_origin": {"admitted": self.admitted_origin, "unit": self.unit_origin},
            "systemd": None if unit is None else {
                "load": unit.load, "active": unit.active, "sub": unit.sub, "enabled": unit.enabled,
                "main_pid": unit.main_pid, "result": unit.result, "exit_status": unit.exit_status,
                "restarts": unit.restarts,
            },
            "systemd_problem": self.systemd_problem,
            "listener": {"url": self.listener.url, "answering": self.listener.answering,
                         "version": self.listener.version, "problem": self.listener.problem},
            "grant": {
                "recorded": self.grant is not None,
                "grant": None if self.grant is None else self.grant.grant,
                "recorded_at": None if self.grant is None else self.grant.recorded_at.isoformat(),
                "service_pid": None if self.grant is None else self.grant.service_pid,
                "problem": self.grant_problem,
            },
            "stopped": None if (gone := self.stopped) is None else {
                "given_back": gone.given_back, "grant": gone.grant, "reason": gone.reason, "says": gone.describe(),
                "recover": None if gone.given_back and gone.grant is None else RECOVER,
            },
            "linger": self.linger,
        }  # fmt: skip

    def lines(self) -> list[str]:
        """The status in words, one fact a line."""
        words = _WORDS.get(self.state, self.state)
        if self.state == "stopped" and self.stopped is not None:
            words = "stopped, GPU given back" if self.stopped.given_back else "stopped, grant kept"
        lines = [f"{UNIT}: {words}" + (f". {self.says}" if self.says else "")]
        unit = self.unit
        if self.systemd_problem is not None:
            lines.append(self.systemd_problem)
        if unit is not None and self.state in ("failed", "restarting"):
            lines.append(_failure(unit, self.state == "restarting"))
        if self.state == "not_answering":
            lines.append(
                f"It says it serves, but its Studio does not answer. {_JOURNAL} `voices service stop`, then "
                "`voices service start`, starts it afresh."
            )
        answers = "answers" + (f" (Voices {self.listener.version})" if self.listener.version else "")
        lines.append(f"Studio: {self.listener.url} {answers if self.listener.answering else 'does not answer'}.")
        if self.listener.problem is not None:
            lines.append(self.listener.problem)
        lines += self._origin_lines()
        if self.grant_problem is not None:
            lines.append(f"GPU grant: {self.grant_problem}")
        elif self.stopped is not None:
            lines.append(_gpu(self.stopped))
        elif self.grant is None:
            lines.append("GPU grant: none recorded.")
        else:
            lines.append(
                f"GPU grant: {self.grant.grant}, recorded {self.grant.recorded_at:%Y-%m-%d %H:%M:%S %Z}. The service "
                "gives it back when it is done with it; if it is stopped, `voices service settle` does."
            )
        if self.installed:
            enabled = f" ({unit.enabled})" if unit is not None and unit.enabled else ""
            lines.append(f"Unit: {self.unit_path}{enabled}.")
        elif self.unit_file_problem is not None:
            lines.append(self.unit_file_problem)
        elif self.state == "not_installed":
            lines.append(f"Unit: not installed; `voices service install` writes {self.unit_path}.")
        else:
            lines.append(f"Unit file: none found at {self.unit_path}.")
        if self.linger is False:
            lines.append("Lingering is off: the service runs only while you are logged in, and not after a reboot.")
        return lines

    def _origin_lines(self) -> list[str]:
        """Which public origin the running Studio admits, and the unit's when that differs or nothing answers."""
        named = f"the unit names {self.unit_origin}" if self.unit_origin else "the unit names none"
        if not self.listener.answering:
            return [f"Public origin: {named}."] if self.installed else []
        admitted = self.admitted_origin
        local = "besides 127.0.0.1 and localhost" if admitted else "only 127.0.0.1 and localhost are admitted"
        lines = [f"Public origin: {admitted or 'none'}; {local}."]
        if self.installed and admitted != self.unit_origin:
            lines.append(
                f"From its next start {named}: `voices service stop`, then `voices service start`, applies it."
            )
        return lines


def read_status(
    places: SparkPlaces,
    unit: UserUnit,
    *,
    ask: Callable[[int], Listener] | None = None,
    linger: Callable[[], bool | None] | None = None,
) -> ServiceStatus:
    """Read the service's status from systemd, its listener (``ask``: :func:`probe`), its grant record and the
    manager's lingering (``linger``: :func:`lingering`)."""
    ask, linger = ask or probe, linger or lingering
    path = unit_path()
    try:
        shown, problem = unit.show(), None
    except VoicesError as error:
        shown, problem = None, str(error)
    listener = ask(places.port)
    state_root = SparkState(places.state)
    try:
        record, grant_problem = peek(state_root), None
    except VoicesError as error:
        record, grant_problem = None, str(error)
    entry = inspect_unit(path, mask_hint=shown is None or shown.load != "masked")
    installed = entry.info is not None
    stage, says = stage_of(shown.says) if shown is not None and shown.says else (None, None)
    state = _state(installed, shown, stage, listener.answering)
    if state == "unknown" and shown is not None:
        problem = shown.diagnosis()
    gone = None
    if state in ("stopped", "failed") and grant_problem is None:
        try:
            gone = stopped(record, last_settle(state_root))
        except VoicesError as error:
            grant_problem = str(error)
    return ServiceStatus(
        state, says, path, installed, shown, problem, listener, record, grant_problem, linger(),
        unit_origin=entry.origin(), stopped=gone, unit_file_problem=entry.problem,
    )  # fmt: skip


def _state(installed: bool, unit: UnitState | None, stage: Stage | None, answering: bool) -> State:
    """Serving only while systemd confirms the unit active and the listener answers."""
    if unit is None or unit.load not in ("loaded", "not-found"):
        return "unknown"
    if unit.active == "inactive":
        return "not_installed" if not installed and unit.load == "not-found" else "stopped"
    if unit.active == "active":
        if stage == "stopping":
            return stage
        if answering:
            return "serving"
        return "not_answering" if stage == "serving" else "starting"
    if unit.active == "activating":  # Until it says it is ready, once its Studio answers.
        if unit.sub in ("auto-restart", "auto-restart-queued"):
            return "restarting"
        return stage if stage in ("settling", "stopping") else "starting"
    if unit.active == "deactivating":
        return "stopping"
    return "failed" if unit.active == "failed" else "unknown"


def _gpu(gone: Stopped) -> str:
    """How a stopped service left the GPU, in one line."""
    if not gone.given_back:
        why = gone.reason or "no settle has said why yet"
        return f"GPU grant: {gone.grant} kept, because {why}. Recover it with {RECOVER}."
    if gone.grant is None:
        return "GPU: given back to the DGX host; no grant is recorded."
    return f"GPU: given back to the DGX host; the record of {gone.grant} was left behind, and {RECOVER} removes it."


def _failure(unit: UnitState, restarting: bool) -> str:
    if unit.exit_status == EXIT_REFUSED:
        return f"It refused to start (exit status {EXIT_REFUSED}): a restart cannot fix it. {_JOURNAL}"
    again = ""
    if restarting:
        again = (
            " and systemd has queued its restart"
            if unit.sub == "auto-restart-queued"
            else " and systemd starts it again in a few seconds"
        )
    return f"It ended with exit status {unit.exit_status} ({unit.result}){again}. {_JOURNAL}"
