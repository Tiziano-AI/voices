"""``voices engine install``: build the DGX Spark's speech engine environment, offline, from a folder of wheels.

It runs exactly these, each as an argument vector with absolute paths, never through a shell, with an environment of
its own whose home, caches and temporary files are a scratch folder inside the engine's folder:

1. ``<python> -I -S -c <probe>``: the interpreter the person names must be CPython 3.14.9 (a regular build).
2. ``<python> -I -m venv <engine>``: the environment, with the pip that interpreter carries (``ensurepip``).
3. ``<engine>/bin/python -I -m pip install --isolated --no-index --find-links <wheelhouse> --only-binary :all:
   --no-deps --require-hashes ... -r <lock>``: the lock's wheels, every file checked against its SHA-256, nothing
   built from source, no index, no cache and no configuration read.
4. ``<engine>/bin/python -I -m pip uninstall ... pip``: the installer leaves, so the environment is exactly the lock.
5. The probe again with the environment's interpreter, and the installed distributions read against the lock.

Only then, after the disk is flushed, the receipt is written: an engine without one is unfinished. Before anything
runs, an installed engine that matches its lock ends the command (repeating it changes nothing), one that does not
is refused and left as it is, and the wheelhouse must hold a wheel for every pin. An unfinished engine, left by an
install that stopped part way, is removed whole and built again, never resumed; an install that fails removes what
it built. Installs into one folder take turns through a lock on that folder's parent. Nothing outside the engine's
folder is written, apart from creating its parent folders. ``docs/spark-engine.md`` owns this.
"""

import fcntl
import json
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from voices.domain.errors import EngineInstallError, InvalidInputError
from voices.spark.engine_env import (
    ENGINE_ID,
    PYTHON_VERSION,
    RECEIPT,
    EngineReport,
    Lock,
    Receipt,
    canonical,
    compare,
    inspect_engine,
    installed_distributions,
    shipped_lock,
)
from voices.store import durable

SCRATCH: Final = ".voices-install"  # The installer's home, caches and temporary files, inside the engine's folder.
PROBE: Final = (
    "import json, sys; print(json.dumps({'implementation': sys.implementation.name, 'version': "
    "'.'.join(map(str, sys.version_info[:3])), 'abiflags': sys.abiflags, 'prefix': sys.prefix}))"
)
PROBE_ENVIRONMENT: Final = {"LC_ALL": "C.UTF-8", "PATH": "/usr/bin:/bin"}  # A probe writes nothing.
PROBE_WITHIN: Final = 30.0
VENV_WITHIN: Final = 300.0
PIP_WITHIN: Final = 3600.0  # Unpacking several GB of CUDA wheels and compiling their bytecode.
_TAIL: Final = 12  # Lines of a failed step's own output an error carries.

Outcome = Literal["installed", "already_installed"]


@dataclass(frozen=True, slots=True)
class Ran:
    """How one installer process ended: its exit status and its two outputs."""

    status: int
    stdout: str
    stderr: str


# Run one argument vector with exactly this environment, in this folder, within this many seconds.
Runner = Callable[[Sequence[str], Mapping[str, str], Path, float], Ran]


@dataclass(frozen=True, slots=True)
class Installed:
    """What ``install`` did: built the engine, or found it installed; whether it first removed an unfinished one."""

    outcome: Outcome
    replaced_unfinished: bool
    report: EngineReport


def run_installer(argv: Sequence[str], env: Mapping[str, str], cwd: Path, within: float) -> Ran:
    """Run one installer process as its own process group, no shell, stdin closed, its output kept; on a timeout, or
    anything that interrupts the wait (Ctrl-C), end the whole group before going on."""
    try:
        child = subprocess.Popen(
            list(argv), env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True,
        )  # fmt: skip
    except OSError as error:
        raise EngineInstallError(f"Cannot run {argv[0]}: {error.strerror or error}.") from error
    with child:
        try:
            stdout, stderr = child.communicate(timeout=within)
        except subprocess.TimeoutExpired:
            _end_group(child)
            raise EngineInstallError(f"`{' '.join(argv[:4])} ...` did not finish within {within:g} s, so Voices "
                                     "stopped it.") from None  # fmt: skip
        except BaseException:
            _end_group(child)
            raise
    return Ran(child.returncode, stdout, stderr)


def installer_environment(scratch: Path) -> dict[str, str]:
    """The whole environment of every installer process: nothing of the person's, so no index, proxy, token,
    configuration or preload reaches pip; its home, caches and temporary files stay in ``scratch``."""
    return {
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "XDG_CACHE_HOME": str(scratch),
        "XDG_CONFIG_HOME": str(scratch),
        "PYTHONNOUSERSITE": "1",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/bin:/bin",
    }


def pip_install(python: Path, wheelhouse: Path, lock: Path) -> list[str]:
    """The one install command: offline, from the wheelhouse only, every wheel's hash required, no source builds."""
    return [
        str(python), "-I", "-m", "pip", "install", "--isolated", "--no-input", "--disable-pip-version-check",
        "--no-cache-dir", "--progress-bar", "off", "--no-index", "--find-links", str(wheelhouse),
        "--only-binary", ":all:", "--no-deps", "--require-hashes", "-r", str(lock),
    ]  # fmt: skip


def install(
    target: Path,
    wheelhouse: Path,
    python: Path,
    *,
    run: Runner = run_installer,
    say: Callable[[str], None] = lambda _line: None,
    lock: Lock | None = None,
    sync: Callable[[], None] = os.sync,
) -> Installed:
    """Install the engine at ``target`` from ``wheelhouse`` with the interpreter ``python``, all absolute paths."""
    for path in (target, wheelhouse, python):
        if not path.is_absolute():
            raise InvalidInputError(f"{path} is not an absolute path.")
    lock = lock or shipped_lock()
    parent = _lock_parent(target.parent)
    try:
        found = inspect_engine(target, lock)
        if found.state == "installed":
            return Installed("already_installed", False, found)
        if found.state == "damaged":
            raise EngineInstallError(found.refusal() or "")
        _check_wheelhouse(wheelhouse, lock)
        _check_interpreter(run, python, target.parent)
        try:
            if found.state == "incomplete":
                say(f"Removing the unfinished engine at {target}, left by an install that stopped part way.")
                _remove(parent, target)
            receipt = _build(parent, target, wheelhouse, python, lock, run, say)
            sync()  # Every installed file reaches the disk before the receipt says the engine is finished.
            _write_receipt(target, receipt)
        except BaseException as error:
            with suppress(OSError, EngineInstallError):  # What stays is unfinished: the next install redoes it.
                _remove(parent, target)
            if isinstance(error, OSError):
                raise EngineInstallError(f"Installing the engine at {target} failed: {error}.") from error
            raise
    finally:
        os.close(parent)  # Also lets go of the install lock.
    report = inspect_engine(target, lock)
    if report.state != "installed":
        raise EngineInstallError(report.refusal() or "")
    return Installed("installed", found.state == "incomplete", report)


def _build(
    parent: int, target: Path, wheelhouse: Path, python: Path, lock: Lock, run: Runner, say: Callable[[str], None]
) -> Receipt:
    durable.make_directory(parent, target.name, 0o755)
    scratch = target / SCRATCH
    os.mkdir(scratch, 0o700)
    env, engine_python = installer_environment(scratch), target / "bin" / "python"
    say(f"Creating the engine environment at {target} with {python}.")
    _step(run, [str(python), "-I", "-m", "venv", str(target)], env, scratch, VENV_WITHIN, "Creating the environment")
    say(f"Installing the {len(lock.pins)} packages of the lock from {wheelhouse}, offline, each wheel checked "
        "against its SHA-256.")  # fmt: skip
    _step(run, pip_install(engine_python, wheelhouse, lock.path), env, scratch, PIP_WITHIN, "Installing the lock")
    uninstall = [str(engine_python), "-I", "-m", "pip", "uninstall", "--isolated", "--no-input",
                 "--disable-pip-version-check", "--yes", "pip"]  # fmt: skip
    _step(run, uninstall, env, scratch, VENV_WITHIN, "Removing the installer")
    say("Checking the environment's interpreter and packages against the lock.")
    facts = _probe(run, engine_python, target)
    if facts is None or _wrong_build(facts) or os.path.realpath(facts["prefix"]) != os.path.realpath(target):
        raise EngineInstallError(f"The new environment's interpreter {engine_python} does not run as CPython "
                                 f"{PYTHON_VERSION} in {target}: it answered {facts}.")  # fmt: skip
    _remove_scratch(target)
    drift = compare(lock, installed_distributions(target))
    if drift.words():
        raise EngineInstallError(f"The installed packages differ from the lock: {'; '.join(drift.words())}.")
    return Receipt(lock.sha256, PYTHON_VERSION, os.path.realpath(engine_python))


def _step(run: Runner, argv: list[str], env: Mapping[str, str], cwd: Path, within: float, what: str) -> None:
    ran = run(argv, env, cwd, within)
    if ran.status != 0:
        tail = "\n".join((ran.stderr + ran.stdout).strip().splitlines()[-_TAIL:])
        raise EngineInstallError(f"{what} failed (exit status {ran.status}), so nothing was installed:\n{tail}")


def _check_interpreter(run: Runner, python: Path, cwd: Path) -> None:
    """Refuse an interpreter the person names unless it runs and is CPython 3.14.9, a regular build."""
    if not (python.is_file() and os.access(python, os.X_OK)):
        raise InvalidInputError(f"{python} is not an interpreter this user can run.")
    facts = _probe(run, python, cwd)
    if facts is None:
        raise InvalidInputError(f"{python} did not answer as a Python interpreter.")
    if _wrong_build(facts):
        raise InvalidInputError(
            f"The speech engine {ENGINE_ID} needs CPython {PYTHON_VERSION}, a regular build, which its lock's wheels "
            f"are made for; {python} is {facts['implementation']} {facts['version']}{facts['abiflags']}."
        )


def _wrong_build(facts: Mapping[str, str]) -> bool:
    return facts["implementation"] != "cpython" or facts["version"] != PYTHON_VERSION or bool(facts["abiflags"])


def _probe(run: Runner, python: Path, cwd: Path) -> dict[str, str] | None:
    """What the interpreter says it is, asked without its site packages (``-S``), so nothing installed runs."""
    ran = run([str(python), "-I", "-S", "-c", PROBE], PROBE_ENVIRONMENT, cwd, PROBE_WITHIN)
    return _probe_facts(ran)


def _probe_facts(ran: Ran) -> dict[str, str] | None:
    if ran.status != 0:
        return None
    try:
        facts: object = json.loads(ran.stdout)
    except ValueError:
        return None
    if not isinstance(facts, dict):
        return None
    values = cast(dict[str, object], facts)
    keys = ("implementation", "version", "abiflags", "prefix")
    if set(values) != set(keys) or not all(isinstance(values[key], str) for key in keys):
        return None
    return {key: str(values[key]) for key in keys}


def _check_wheelhouse(wheelhouse: Path, lock: Lock) -> None:
    """Every pin needs a wheel of its name and version in the folder (pip then checks its hash); say all that lack
    one at once, before anything is created."""
    try:
        names = os.listdir(wheelhouse)
    except OSError as error:
        raise InvalidInputError(f"The wheelhouse {wheelhouse} cannot be read: {error.strerror or error}.") from error
    found: set[tuple[str, str]] = set()
    for name in names:
        parts = name.removesuffix(".whl").split("-")
        if name.endswith(".whl") and len(parts) in (5, 6) and (wheelhouse / name).is_file():
            found.add((canonical(parts[0]), parts[1]))
    lacking = [f"{pin.name}=={pin.version}" for key, pin in lock.pins.items() if (key, pin.version) not in found]
    if lacking:
        shown = ", ".join(lacking[:10]) + ("" if len(lacking) <= 10 else f" and {len(lacking) - 10} more")
        raise InvalidInputError(
            f"The wheelhouse {wheelhouse} lacks a wheel for {len(lacking)} of the lock's {len(lock.pins)} packages: "
            f"{shown}."
        )


def _lock_parent(folder: Path) -> int:
    """Create the engines' folder where missing and take its install lock, without waiting; return it open."""
    try:
        durable.make_directories(folder)
        parent = durable.open_directory(folder)
    except OSError as error:
        raise EngineInstallError(f"Cannot use the engines' folder {folder}: {error.strerror or error}.") from error
    try:
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(parent)
        raise EngineInstallError(
            f"Another `voices engine install` is installing into {folder}; let it finish first."
        ) from None
    return parent


def _write_receipt(target: Path, receipt: Receipt) -> None:
    """Write the receipt last, whole, and flushed with its folder: from then on the engine is finished."""
    folder = durable.open_directory(target)
    try:
        durable.write_file(folder, f".{RECEIPT}.new", receipt.data(), 0o644)
        durable.sync_file(folder, f".{RECEIPT}.new")
        durable.rename(folder, f".{RECEIPT}.new", RECEIPT)
        durable.sync_directory(folder)
    finally:
        os.close(folder)


def _remove_scratch(target: Path) -> None:
    folder = durable.open_directory(target)
    try:
        if durable.entry(folder, SCRATCH) is not None:
            durable.remove_tree(folder, SCRATCH)
    finally:
        os.close(folder)


def _remove(parent: int, target: Path) -> None:
    """Remove the engine's folder whole, never following a link, and only a folder of this user's."""
    info = durable.entry(parent, target.name)
    if info is None:
        return
    if not durable.is_directory(info) or info.st_uid != os.geteuid():
        raise EngineInstallError(f"{target} is not a folder of this user's, so Voices leaves it as it is.")
    durable.remove_tree(parent, target.name)
    durable.sync_directory(parent)


def _end_group(child: subprocess.Popen[str]) -> None:
    """End the installer's whole process group (venv runs ensurepip as a child of its own) and collect it."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()
