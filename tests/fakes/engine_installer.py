"""A stand-in for the processes ``voices engine install`` runs, acting on disk as the real ones would.

:class:`FakeInstaller` is the install's runner. It answers the interpreter probe; makes what ``venv`` makes
(``bin/python`` linked to the interpreter it was run with, ``pyvenv.cfg``, site-packages, and the pip ``ensurepip``
puts there); installs each pin of the lock file it is handed from the ``--find-links`` folder as pip does, one
``*.dist-info/METADATA`` per wheel, failing as pip's hash check does on a wheel whose bytes are :data:`TAMPERED`;
and uninstalls pip. It records every call and runs nothing real: no interpreter, installer or network.
"""

import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from voices.spark.engine_env import SITE_PACKAGES, EngineReport, Lock, canonical, shipped_lock
from voices.spark.engine_install import Ran, install

TAMPERED = b"tampered"
PIP = ("pip", "26.3")
BASE_PREFIX = "/opt/cpython-3.14.9"


@dataclass(frozen=True)
class Call:
    """One process the install ran."""

    argv: tuple[str, ...]
    env: dict[str, str]
    cwd: Path
    within: float

    @property
    def step(self) -> str:
        """``probe``, ``venv``, ``install`` or ``uninstall``."""
        flags = self.argv[1:5]
        if flags[:3] == ("-I", "-S", "-c"):
            return "probe"
        if flags[:3] == ("-I", "-m", "venv"):
            return "venv"
        if flags[:3] == ("-I", "-m", "pip") and flags[3] in ("install", "uninstall"):
            return flags[3]
        raise AssertionError(f"the install ran something unexpected: {self.argv}")


@dataclass
class FakeInstaller:
    """The installer's processes. ``fail`` makes a step answer as given; ``versions`` makes pip install another
    version of a canonical name; ``leave`` makes pip leave other distributions (``name==version``); ``before`` runs
    before a step acts (a test raises there to stop the install part way)."""

    version: str = "3.14.9"
    implementation: str = "cpython"
    abiflags: str = ""
    fail: dict[str, Ran] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)
    leave: tuple[str, ...] = ()
    before: dict[str, Callable[[], None]] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)

    def __call__(self, argv: Sequence[str], env: Mapping[str, str], cwd: Path, within: float) -> Ran:
        call = Call(tuple(argv), dict(env), cwd, within)
        self.calls.append(call)
        if call.step in self.before:
            self.before[call.step]()
        if call.step in self.fail:
            return self.fail[call.step]
        return {"probe": self._probe, "venv": self._venv, "install": self._install, "uninstall": self._uninstall}[
            call.step
        ](call)

    @property
    def steps(self) -> list[str]:
        return [call.step for call in self.calls]

    def _probe(self, call: Call) -> Ran:
        interpreter = Path(call.argv[0])
        environment = interpreter.parent.parent
        prefix = str(environment) if (environment / "pyvenv.cfg").is_file() else BASE_PREFIX
        facts = {"implementation": self.implementation, "version": self.version, "abiflags": self.abiflags,
                 "prefix": prefix}  # fmt: skip
        return Ran(0, json.dumps(facts) + "\n", "")

    def _venv(self, call: Call) -> Ran:
        target = Path(call.argv[-1])
        (target / "bin").mkdir(parents=True, exist_ok=True)
        (target / "bin" / "python").symlink_to(call.argv[0])
        # As venv does, ``home`` is the base interpreter's folder, so the link runs as an environment of it.
        home = Path(os.path.realpath(call.argv[0])).parent
        (target / "pyvenv.cfg").write_text(f"home = {home}\ninclude-system-site-packages = false\n")
        (target / SITE_PACKAGES).mkdir(parents=True)
        dist_info(target / SITE_PACKAGES, *PIP)
        return Ran(0, "", "")

    def _install(self, call: Call) -> Ran:
        argv = list(call.argv)
        wheelhouse, lock = Path(argv[argv.index("--find-links") + 1]), Path(argv[argv.index("-r") + 1])
        site = Path(argv[0]).parent.parent / SITE_PACKAGES
        wheels = {_wheel_key(path.name): path for path in wheelhouse.iterdir() if path.name.endswith(".whl")}
        for line in lock.read_text().splitlines():
            name, version = re.match(r"([^=]+)==(\S+)", line).groups()  # type: ignore[union-attr]
            wheel = wheels.get((canonical(name), version))
            if wheel is None:
                return Ran(1, "", f"ERROR: Could not find a version that satisfies the requirement {name}=={version}")
            if wheel.read_bytes() == TAMPERED:
                return Ran(1, "", f"ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE.\n"
                                  f"    {name}=={version} from {wheel}:\n        Expected sha256 ...")  # fmt: skip
            dist_info(site, name, self.versions.get(canonical(name), version))
        for pin in self.leave:
            dist_info(site, *pin.split("=="))
        return Ran(0, f"Successfully installed {len(wheels)} packages\n", "")

    def _uninstall(self, call: Call) -> Ran:
        site = Path(call.argv[0]).parent.parent / SITE_PACKAGES
        shutil.rmtree(site / f"{PIP[0]}-{PIP[1]}.dist-info")
        return Ran(0, f"Successfully uninstalled {PIP[0]}-{PIP[1]}\n", "")


def dist_info(site: Path, name: str, version: str) -> Path:
    """What installing one wheel leaves in site-packages, as far as the engine's lock check reads it."""
    folder = site / f"{name.replace('-', '_')}-{version}.dist-info"
    folder.mkdir()
    (folder / "METADATA").write_text(f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n\nA package.\n")
    return folder


def wheelhouse(folder: Path, lock: Lock | None = None) -> Path:
    """A folder of stand-in wheels, one per pin of the lock, named as wheels are."""
    folder.mkdir(parents=True, exist_ok=True)
    for pin in (lock or shipped_lock()).pins.values():
        (folder / f"{pin.name.replace('-', '_')}-{pin.version}-py3-none-any.whl").write_bytes(b"wheel")
    return folder


def installed_engine(target: Path, python: Path = Path(sys.executable)) -> EngineReport:
    """A finished engine at ``target`` whose interpreter is ``python``, made by the real install with the stand-in
    installer from a stand-in wheelhouse beside it."""
    wheels = wheelhouse(target.parent / f"{target.name}-wheels")
    done = install(target, wheels, python, run=FakeInstaller(), sync=lambda: None)
    assert done.report.state == "installed", done.report.problems
    return done.report


def tree(root: Path, *, without: Path | None = None) -> dict[str, tuple[str, int, int]]:
    """Every name under ``root`` (but ``without``), with its kind, and a file's size and modification time: what a
    write changes. A folder's own times are left out: what is added to or removed from it shows by name."""
    found: dict[str, tuple[str, int, int]] = {}
    for folder, folders, files in os.walk(root):
        for name in [*folders, *files]:
            path = Path(folder) / name
            if without is not None and (path == without or without in path.parents):
                continue
            info = path.lstat()
            kind = "link" if path.is_symlink() else "dir" if path.is_dir() else "file"
            changed = (info.st_size, info.st_mtime_ns) if kind == "file" else (0, 0)
            found[str(path.relative_to(root))] = (kind, *changed)
    return found


def _wheel_key(name: str) -> tuple[str, str]:
    parts = name.removesuffix(".whl").split("-")
    return canonical(parts[0]), parts[1]
