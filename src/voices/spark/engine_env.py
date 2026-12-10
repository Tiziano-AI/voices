"""The DGX Spark speech engine environment: lock, path, and read-only lock inspection (``docs/spark-engine.md``).

The worker runs in locked CPython 3.14.9 env ``f-5151`` at ``~/.local/share/voices/engines/f-5151-<12-hex>``.
:mod:`voices.spark.engine_install` writes ``.voices-engine-installing.json`` while staging and ``voices-engine.json``
last; :func:`inspect_engine` only reads disk and never runs the interpreter.
"""

import hashlib
import json
import os
import re
import stat
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal, cast

from voices.domain.errors import EngineInstallError
from voices.store import durable

ENGINE_ID: Final = "f-5151"
PYTHON_VERSION: Final = "3.14.9"  # The interpreter the lock was made for; its wheels are cp314.
LOCK_SHA256: Final = "d72545d4dfa8313eb7d01557197a2ac6750f7042bc5d33fb15f07241e53211af"
LOCK_FILE: Final = Path(__file__).parent / "engine_lock" / f"{ENGINE_ID}.offline.txt"
ENGINE: Final = Path("~/.local/share/voices/engines") / f"{ENGINE_ID}-{LOCK_SHA256[:12]}"
RECEIPT: Final = "voices-engine.json"
INSTALLING: Final = ".voices-engine-installing.json"
SITE_PACKAGES: Final = Path("lib") / f"python{PYTHON_VERSION.rsplit('.', 1)[0]}" / "site-packages"
INSTALL: Final = "voices engine install --wheelhouse <folder of its wheels> --python <path of CPython 3.14.9>"
SCHEMA: Final = 1
MAX_RECEIPT: Final = 4096
_LINE: Final = re.compile(
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)==([A-Za-z0-9.+!_-]+) --hash=sha256:([0-9a-f]{64})"
)
_RECEIPT_KEYS: Final = frozenset(("schema", "engine", "lock_sha256", "python", "interpreter"))
_INSTALLING_KEYS: Final = frozenset(("schema", "engine", "lock_sha256", "device", "inode"))
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_VERSION: Final = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_SHOWN: Final = 5  # How many names a problem lists before it counts the rest.

EngineState = Literal["installed", "missing", "incomplete", "damaged"]


def canonical(name: str) -> str:
    """A distribution's name as the packaging standards compare it: lowercase, runs of ``-_.`` as one ``-``."""
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass(frozen=True, slots=True)
class Pin:
    """One locked distribution: its name as the lock spells it, its exact version, the SHA-256 of its one wheel."""

    name: str
    version: str
    sha256: str


@dataclass(frozen=True, slots=True)
class Lock:
    """The engine's lock: the file, its SHA-256, each pin by canonical name, and its exact verified bytes."""

    path: Path
    sha256: str
    pins: Mapping[str, Pin]
    raw: bytes


def parse_lock(data: bytes, path: Path) -> Lock:
    """Read a lock as data: each line ``name==version --hash=sha256:<64 hex>``, each name once."""
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError as error:
        raise EngineInstallError(f"The engine lock {path} is not plain ASCII text.") from error
    if not text.endswith("\n"):
        raise EngineInstallError(f"The engine lock {path} does not end with a line break.")
    pins: dict[str, Pin] = {}
    for number, line in enumerate(text[:-1].split("\n"), start=1):
        found = _LINE.fullmatch(line)
        if found is None:
            raise EngineInstallError(f"Line {number} of the engine lock {path} is not one pinned wheel: {line!r}.")
        name, version, sha256 = found.groups()
        if canonical(name) in pins:
            raise EngineInstallError(f"The engine lock {path} names {name} twice.")
        pins[canonical(name)] = Pin(name, version, sha256)
    return Lock(path, hashlib.sha256(data).hexdigest(), MappingProxyType(pins), data)


@cache
def shipped_lock() -> Lock:
    """The lock this Voices install carries, refused unless its bytes are the ones this code names."""
    try:
        data = LOCK_FILE.read_bytes()
    except OSError as error:
        raise EngineInstallError(f"This Voices install lacks its engine lock {LOCK_FILE}; reinstall Voices.") from error
    if hashlib.sha256(data).hexdigest() != LOCK_SHA256:
        raise EngineInstallError(f"This Voices install's engine lock {LOCK_FILE} has been changed; reinstall Voices.")
    return parse_lock(data, LOCK_FILE)


@dataclass(frozen=True, slots=True)
class Receipt:
    """What a finished install recorded: lock SHA-256, interpreter version, and resolved ``bin/python`` target."""

    lock_sha256: str
    python: str
    interpreter: str

    def data(self) -> bytes:
        fields: dict[str, object] = {
            "schema": SCHEMA,
            "engine": ENGINE_ID,
            "lock_sha256": self.lock_sha256,
            "python": self.python,
            "interpreter": self.interpreter,
        }
        return (json.dumps(fields, sort_keys=True, indent=1) + "\n").encode("utf-8")


@dataclass(frozen=True, slots=True)
class InstallingMarker:
    """Identity of a staging folder this installer created, bound to its own device and inode."""

    lock_sha256: str
    device: int
    inode: int

    def data(self) -> bytes:
        fields: dict[str, object] = {
            "schema": SCHEMA,
            "engine": ENGINE_ID,
            "lock_sha256": self.lock_sha256,
            "device": self.device,
            "inode": self.inode,
        }
        return (json.dumps(fields, sort_keys=True, indent=1) + "\n").encode("utf-8")


@dataclass(frozen=True, slots=True)
class Drift:
    """How installed distributions differ from the lock (``other``: name, locked, installed)."""

    missing: tuple[str, ...]
    unexpected: tuple[str, ...]
    other: tuple[tuple[str, str, str], ...]

    def words(self) -> list[str]:
        said: list[str] = []
        if self.missing:
            said.append(f"{_count(self.missing, 'locked package')} not installed ({_some(self.missing)})")
        if self.unexpected:
            said.append(f"{_count(self.unexpected, 'package')} the lock does not name ({_some(self.unexpected)})")
        if self.other:
            shown = tuple(f"{name} {installed} instead of {locked}" for name, locked, installed in self.other)
            said.append(f"{_count(self.other, 'package')} at another version ({_some(shown)})")
        return said


@dataclass(frozen=True, slots=True)
class EngineReport:
    """What :func:`inspect_engine` found at ``path``."""

    path: Path
    state: EngineState
    problems: tuple[str, ...]
    receipt: Receipt | None = None
    packages: tuple[tuple[str, str], ...] | None = None
    drift: Drift | None = None
    locked: int | None = None

    @property
    def python(self) -> Path:
        """The interpreter the worker runs on."""
        return self.path / "bin" / "python"

    def refusal(self) -> str | None:
        """Why the service cannot start its worker; None when installed."""
        if self.state == "installed":
            return None
        if self.state == "missing":
            return f"The speech engine is not installed: {self.path} is not there. `{INSTALL}` installs it, offline."
        if self.state == "incomplete":
            return (
                f"The speech engine at {self.path} is unfinished: an install stopped part way. `{INSTALL}` redoes it."
            )
        if self.receipt is None:
            return (
                f"The path {self.path} cannot be verified as a Voices speech engine: {'; '.join(self.problems)}. "
                f"Voices leaves it in place: inspect {self.path} and its owner, move or clear it only after "
                f"confirming nothing else uses it, then run `{INSTALL}`."
            )
        return (
            f"The speech engine at {self.path} does not match its lock: {'; '.join(self.problems)}. Voices replaces "
            f"only an unfinished engine by itself: stop the service, remove {self.path}, then run `{INSTALL}`."
        )

    def document(self) -> dict[str, object]:
        """The engine as doctor and ``voices engine install`` report it."""
        packages: dict[str, object] | None = None
        if self.packages is not None and self.drift is not None:
            packages = {
                "locked": self.locked,
                "installed": len(self.packages),
                "missing": list(self.drift.missing),
                "unexpected": list(self.drift.unexpected),
                "other_versions": [{"name": n, "locked": lk, "installed": i} for n, lk, i in self.drift.other],
            }
        return {
            "id": ENGINE_ID,
            "path": str(self.path),
            "python": str(self.python),
            "requires_python": PYTHON_VERSION,
            "lock_sha256": LOCK_SHA256,
            "state": self.state,
            "interpreter": None if self.receipt is None else self.receipt.interpreter,
            "packages": packages,
            "problems": list(self.problems),
        }


def inspect_engine(path: Path, lock: Lock | None = None) -> EngineReport:
    """Read what is at ``path`` against the lock: never write, never run anything."""
    try:
        lock = lock or shipped_lock()
    except EngineInstallError as error:  # Said as one of the engine's problems, which end without a full stop.
        return EngineReport(path, "damaged", (str(error).rstrip("."),))
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return EngineReport(path, "missing", ("it is not installed",))
    except OSError as error:
        return EngineReport(path, "damaged", (f"it cannot be read: {error.strerror or error}",))
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        return EngineReport(path, "damaged", ("it is not a folder of this user's",))
    try:
        folder = durable.open_directory(path)
    except FileNotFoundError:
        return EngineReport(path, "missing", ("it is not installed",))
    except OSError as error:
        return EngineReport(path, "damaged", (f"it cannot be read: {error.strerror or error}",))
    try:
        folder_info = os.fstat(folder)
        if folder_info.st_uid != os.geteuid() or (folder_info.st_dev, folder_info.st_ino) != (info.st_dev, info.st_ino):
            return EngineReport(path, "damaged", ("it is not a folder of this user's",))
        try:
            receipt = read_receipt_fd(folder, path / RECEIPT)
        except EngineInstallError as error:
            return EngineReport(path, "damaged", (str(error),))
        if receipt is None:
            try:
                marker = read_installing_marker(folder, folder_info, lock)
            except EngineInstallError as error:
                return EngineReport(path, "damaged", (str(error),))
            if marker is None:
                missing_marker = "it is an existing folder with no Voices receipt or install marker"
                return EngineReport(path, "damaged", (missing_marker,))
            return EngineReport(path, "incomplete", ("an install of it never finished",))
    finally:
        os.close(folder)
    problems: list[str] = []
    if receipt.lock_sha256 != lock.sha256:
        problems.append(f"it was installed from another lock (SHA-256 {receipt.lock_sha256})")
    problems += _interpreter_problems(path / "bin" / "python", receipt)
    try:
        packages = installed_distributions(path)
    except OSError as error:
        problems.append(f"its packages cannot be read: {error.strerror or error}")
        return EngineReport(path, "damaged", tuple(problems), receipt, locked=len(lock.pins))
    drift = compare(lock, packages)
    problems += drift.words()
    state: EngineState = "damaged" if problems else "installed"
    return EngineReport(path, state, tuple(problems), receipt, packages, drift, len(lock.pins))


def read_receipt(path: Path) -> Receipt | None:
    """The receipt of a finished install, or None when there is none; a receipt that is not one is refused."""
    try:
        folder = durable.open_directory(path)
    except OSError as error:
        raise EngineInstallError(f"its receipt {path / RECEIPT} cannot be read: {error.strerror or error}") from error
    try:
        return read_receipt_fd(folder, path / RECEIPT)
    finally:
        os.close(folder)


def read_receipt_fd(folder: int, where: Path) -> Receipt | None:
    """Read ``RECEIPT`` inside an open engine directory descriptor."""
    data = _read_small_file(folder, RECEIPT, f"its receipt {where}")
    if data is None:
        return None
    receipt = _receipt(_parse_json(data))
    if receipt is None:
        raise EngineInstallError(f"its receipt {where} is not one Voices wrote")
    return receipt


def read_installing_marker(folder: int, folder_info: os.stat_result, lock: Lock) -> InstallingMarker | None:
    """Read the staging marker inside ``folder``."""
    data = _read_small_file(folder, INSTALLING, f"its install marker {INSTALLING}")
    if data is None:
        return None
    marker = _installing_marker(_parse_json(data), folder_info, lock)
    if marker is None:
        raise EngineInstallError(f"its install marker {INSTALLING} is not one Voices wrote for this folder")
    return marker


def _read_small_file(folder: int, name: str, label: str) -> bytes | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise EngineInstallError(f"{label} cannot be read: {error.strerror or error}") from error
    try:
        meta = os.fstat(fd)
        return os.read(fd, MAX_RECEIPT + 1) if stat.S_ISREG(meta.st_mode) and meta.st_uid == os.geteuid() else b""
    finally:
        os.close(fd)


def _parse_json(data: bytes) -> object:
    try:
        return json.loads(data.decode("utf-8")) if 0 < len(data) <= MAX_RECEIPT else None
    except ValueError:
        return None


def installed_distributions(path: Path) -> tuple[tuple[str, str], ...]:
    """Installed ``(canonical name, version)`` pairs from ``*.dist-info/METADATA`` in site-packages."""
    site = path / SITE_PACKAGES
    found: list[tuple[str, str]] = []
    for entry in sorted(os.listdir(site)):
        if entry.endswith(".dist-info") and (site / entry).is_dir():
            name, version = _metadata(site / entry / "METADATA")
            found.append((canonical(name), version))
    return tuple(found)


def compare(lock: Lock, packages: Sequence[tuple[str, str]]) -> Drift:
    """Compare ``packages`` against ``lock``; duplicates count once as installed and again as unexpected."""
    installed: dict[str, str] = {}
    unexpected: list[str] = []
    for key, version in packages:
        if key in lock.pins and key not in installed:
            installed[key] = version
        else:
            unexpected.append(f"{key}=={version}")
    missing = tuple(f"{pin.name}=={pin.version}" for key, pin in lock.pins.items() if key not in installed)
    other = tuple(
        (pin.name, pin.version, installed[key])
        for key, pin in lock.pins.items()
        if key in installed and installed[key] != pin.version
    )
    return Drift(missing, tuple(unexpected), other)


def _receipt(fields: object) -> Receipt | None:
    if not isinstance(fields, dict):
        return None
    values = cast(dict[str, object], fields)
    if set(values) != _RECEIPT_KEYS or type(values["schema"]) is not int or values["schema"] != SCHEMA:
        return None
    lock_sha256, python, interpreter = values["lock_sha256"], values["python"], values["interpreter"]
    if values["engine"] != ENGINE_ID or not isinstance(lock_sha256, str) or _SHA256.fullmatch(lock_sha256) is None:
        return None
    if not isinstance(python, str) or _VERSION.fullmatch(python) is None or not _valid_interpreter(interpreter):
        return None
    return Receipt(lock_sha256, python, cast(str, interpreter))


def _valid_interpreter(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or value == "/":
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not any(unicodedata.category(ch) == "Cc" for ch in value) and os.path.normpath(value) == value


def _installing_marker(fields: object, folder_info: os.stat_result, lock: Lock) -> InstallingMarker | None:
    if not isinstance(fields, dict):
        return None
    values = cast(dict[str, object], fields)
    if set(values) != _INSTALLING_KEYS or type(values["schema"]) is not int or values["schema"] != SCHEMA:
        return None
    device, inode = values["device"], values["inode"]
    if values["engine"] != ENGINE_ID or values["lock_sha256"] != lock.sha256:
        return None
    if type(device) is not int or type(inode) is not int or (device, inode) != (folder_info.st_dev, folder_info.st_ino):
        return None
    return InstallingMarker(lock.sha256, device, inode)


def _metadata(path: Path) -> tuple[str, str]:
    """Read ``Name`` and ``Version`` headers from a METADATA file."""
    fields: dict[str, str] = {}
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if not line.strip():
                break
            key, colon, value = line.partition(":")
            if colon and key in ("Name", "Version") and key not in fields:
                fields[key] = value.strip()
    if "Name" not in fields or "Version" not in fields:
        raise OSError(f"{path} names no package and version")
    return fields["Name"], fields["Version"]


def _interpreter_problems(python: Path, receipt: Receipt) -> list[str]:
    if receipt.python != PYTHON_VERSION:
        return [f"it was installed on CPython {receipt.python}, not {PYTHON_VERSION}"]
    if not (python.is_file() and os.access(python, os.X_OK)):
        return [f"its interpreter {python} is gone (it led to {receipt.interpreter})"]
    now = os.path.realpath(python)
    if now != receipt.interpreter:
        return [f"its interpreter {python} now leads to {now}, not to the {receipt.interpreter} it was installed with"]
    return []


def _count(items: tuple[object, ...], noun: str) -> str:
    return f"{len(items)} {noun}{'' if len(items) == 1 else 's'}"


def _some(items: tuple[str, ...]) -> str:
    shown = ", ".join(items[:_SHOWN])
    return shown if len(items) <= _SHOWN else f"{shown} and {len(items) - _SHOWN} more"
