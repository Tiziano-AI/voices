"""``voices engine install`` and the engine's inspection: the lock as data, the exact installer processes, the receipt
written last, a repeat that changes nothing, an unfinished engine replaced whole, a differing one refused untouched.

The installer's processes are :class:`fakes.engine_installer.FakeInstaller`; ``test_engine_processes.py`` runs the
real ones.
"""

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from fakes.engine_installer import TAMPERED, FakeInstaller, dist_info, tree, wheelhouse
from spark_cli_rig import run, said

from voices import cli_engine
from voices.domain.errors import EngineInstallError, InvalidInputError
from voices.spark import engine_env
from voices.spark.engine_env import (
    ENGINE,
    INSTALLING,
    LOCK_FILE,
    RECEIPT,
    SITE_PACKAGES,
    InstallingMarker,
    Receipt,
    canonical,
    inspect_engine,
    parse_lock,
    shipped_lock,
)
from voices.spark.engine_install import LOCK_COPY, PROBE, SCRATCH, Ran, install
from voices.spark.places import SparkPlaces

PYTHON = Path(sys.executable)
TRIAL_LOCK = "d72545d4dfa8313eb7d01557197a2ac6750f7042bc5d33fb15f07241e53211af"  # The trial's recorded SHA-256.
GOOD = f"torch==2.15.0+cu132 --hash=sha256:{'a' * 64}"


def noop() -> None:
    """Stands in for flushing the disk."""


def where(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "engines" / "f-5151-test", wheelhouse(tmp_path / "wheels")


def test_the_shipped_lock_is_the_trials_and_pins_every_requirement_of_its_input():
    assert hashlib.sha256(LOCK_FILE.read_bytes()).hexdigest() == TRIAL_LOCK
    lock = shipped_lock()
    assert len(lock.pins) == 109 and lock.pins["torch"].version == "2.15.0+cu132"
    wanted = (LOCK_FILE.parent / "f-5151.in").read_text().split()
    assert len(wanted) == 20
    for line in wanted:
        name, version = line.split("==")
        assert lock.pins[canonical(name)].version == version, name
    assert ENGINE.name == "f-5151-d72545d4dfa8"  # Another lock is another folder.


@pytest.mark.parametrize(
    "text",
    [
        f"--index-url https://example.com/simple\n{GOOD}\n", f"-r other.txt\n{GOOD}\n", "-e .\n",
        f"torch @ https://example.com/torch.whl --hash=sha256:{'a' * 64}\n", f"{GOOD} --hash=sha256:{'b' * 64}\n",
        "torch==2.15.0+cu132\n", f"torch>=2.15 --hash=sha256:{'a' * 64}\n", f"torch==2.15.0 --hash=md5:{'a' * 32}\n",
        f'torch==2.15.0 ; sys_platform == "linux" --hash=sha256:{"a" * 64}\n', f"# pinned\n{GOOD}\n", f"{GOOD}\n\n",
        GOOD, f"{GOOD}\nTorch==2.14.0 --hash=sha256:{'c' * 64}\n", f"torch==2.15.0+cü132 --hash=sha256:{'a' * 64}\n",
    ],
)  # fmt: skip
def test_a_lock_is_read_only_as_pinned_hashed_wheels(text):
    with pytest.raises(EngineInstallError):
        parse_lock(text.encode(), Path("/lock.txt"))


def test_a_lock_of_pinned_hashed_wheels_is_read_by_canonical_name():
    data = f"{GOOD}\nFoo_Bar.baz==1.0 --hash=sha256:{'b' * 64}\n".encode()
    lock = parse_lock(data, Path("/lock.txt"))
    assert sorted(lock.pins) == ["foo-bar-baz", "torch"] and lock.sha256 == hashlib.sha256(data).hexdigest()
    assert (lock.pins["foo-bar-baz"].name, lock.pins["foo-bar-baz"].sha256) == ("Foo_Bar.baz", "b" * 64)


def test_a_changed_shipped_lock_is_refused_as_needing_voices_reinstalled(tmp_path, monkeypatch):
    target, wheels = where(tmp_path)
    changed = tmp_path / "f-5151.offline.txt"
    changed.write_bytes(LOCK_FILE.read_bytes().replace(b"numpy==2.5.5", b"numpy==2.5.6"))
    monkeypatch.setattr(engine_env, "LOCK_FILE", changed)
    shipped_lock.cache_clear()
    try:
        report = inspect_engine(target)
        with pytest.raises(EngineInstallError) as refused:
            install(target, wheels, PYTHON, run=FakeInstaller(), sync=noop)
    finally:
        shipped_lock.cache_clear()
    words = f"This Voices install's engine lock {changed} has been changed; reinstall Voices"
    assert (report.state, report.problems) == ("damaged", (words,))
    assert f"cannot be verified as a Voices speech engine: {words}. Voices leaves it in place:" in (
        report.refusal() or ""
    )
    assert f"remove {target}" not in (report.refusal() or "")
    assert str(refused.value) == f"{words}." and not target.exists()


def test_install_runs_argument_vectors_only_offline_hashed_and_with_an_environment_of_its_own(tmp_path):
    target, wheels = where(tmp_path)
    target.parent.mkdir()
    before, installer, flushed = tree(tmp_path), FakeInstaller(), list[bool]()

    done = install(target, wheels, PYTHON, run=installer, sync=lambda: flushed.append((target / RECEIPT).exists()))

    assert (done.outcome, done.replaced_unfinished, done.report.state) == ("installed", False, "installed")
    assert installer.steps == ["probe", "venv", "install", "uninstall", "probe"]
    probe, venv, pip, uninstall, again = installer.calls
    engine_python, scratch = str(target / "bin" / "python"), target / SCRATCH
    assert probe.argv == (str(PYTHON), "-I", "-S", "-c", PROBE) and again.argv == (engine_python, *probe.argv[1:])
    assert venv.argv == (str(PYTHON), "-I", "-m", "venv", str(target))
    assert pip.argv == (
        engine_python, "-I", "-m", "pip", "install", "--isolated", "--no-input", "--disable-pip-version-check",
        "--no-cache-dir", "--progress-bar", "off", "--no-index", "--find-links", str(wheels), "--only-binary", ":all:",
        "--no-deps", "--require-hashes", "-r", str(scratch / LOCK_COPY),
    )  # fmt: skip
    assert uninstall.argv == (engine_python, "-I", "-m", "pip", "uninstall", "--isolated", "--no-input",
                              "--disable-pip-version-check", "--yes", "pip")  # fmt: skip
    assert all(Path(call.argv[0]).is_absolute() for call in installer.calls)
    own = {"HOME": str(scratch), "TMPDIR": str(scratch), "XDG_CACHE_HOME": str(scratch),
           "XDG_CONFIG_HOME": str(scratch), "PIP_CONFIG_FILE": os.devnull, "PYTHONNOUSERSITE": "1",
           "LC_ALL": "C.UTF-8", "PATH": "/usr/bin:/bin"}  # fmt: skip
    assert [(call.env, call.cwd) for call in (venv, pip, uninstall)] == [(own, scratch)] * 3
    assert probe.env == again.env == {"LC_ALL": "C.UTF-8", "PATH": "/usr/bin:/bin"} and probe.cwd == target.parent
    assert flushed == [False]  # Every file reached the disk before the receipt existed.
    assert json.loads((target / RECEIPT).read_text()) == {
        "schema": 1, "engine": "f-5151", "lock_sha256": TRIAL_LOCK, "python": "3.14.9",
        "interpreter": os.path.realpath(PYTHON),
    }  # fmt: skip
    assert not scratch.exists() and not (target / INSTALLING).exists()
    assert len(done.report.packages or ()) == 109 and ("pip", "26.3") not in (done.report.packages or ())
    assert tree(tmp_path, without=target) == before  # Nothing outside the engine's folder was written.


def test_repeating_an_install_runs_nothing_and_changes_nothing(tmp_path):
    target, wheels = where(tmp_path)
    install(target, wheels, PYTHON, run=FakeInstaller(), sync=noop)
    before, installer = tree(tmp_path), FakeInstaller()
    done = install(target, wheels, PYTHON, run=installer, sync=noop)
    assert (done.outcome, done.report.state) == ("already_installed", "installed")
    assert installer.calls == [] and tree(tmp_path) == before


def test_an_unfinished_engine_is_removed_whole_and_built_again(tmp_path):
    target, wheels = where(tmp_path)
    install(target, wheels, PYTHON, run=FakeInstaller(), sync=noop)
    (target / RECEIPT).unlink()  # As a SIGKILLed install leaves it: marker bound to this dir, no receipt.
    info = target.stat()
    (target / INSTALLING).write_bytes(InstallingMarker(shipped_lock().sha256, info.st_dev, info.st_ino).data())
    (target / "left-part-way").write_text("")
    assert inspect_engine(target).state == "incomplete"
    lines: list[str] = []
    done = install(target, wheels, PYTHON, run=FakeInstaller(), say=lines.append, sync=noop)
    assert (done.outcome, done.replaced_unfinished, done.report.state) == ("installed", True, "installed")
    assert not (target / "left-part-way").exists()
    assert lines[0] == f"Removing the unfinished engine at {target}, left by an install that stopped part way."


@pytest.mark.parametrize("step", ["venv", "install", "uninstall"])
def test_an_install_stopped_part_way_removes_what_it_built(tmp_path, step):
    target, wheels = where(tmp_path)

    def interrupt() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        install(target, wheels, PYTHON, run=FakeInstaller(before={step: interrupt}), sync=noop)
    assert not target.exists() and target.parent.is_dir()


@pytest.mark.parametrize(
    ("installer", "tamper", "words"),
    [
        (FakeInstaller(fail={"venv": Ran(1, "", "Error: ensurepip is not available")}), False,
         "Creating the environment failed (exit status 1), so nothing was installed:\nError: ensurepip is not"),
        (FakeInstaller(), True, "Installing the lock failed (exit status 1), so nothing was installed:\nERROR: THESE "
                                "PACKAGES DO NOT MATCH THE HASHES"),
        (FakeInstaller(fail={"uninstall": Ran(2, "", "")}), False, "Removing the installer failed (exit status 2)"),
        (FakeInstaller(versions={"numpy": "2.6.0"}), False,
         "1 package at another version (numpy 2.6.0 instead of 2.5.5)"),
        (FakeInstaller(leave=("wheel==0.46.3",)), False, "1 package the lock does not name (wheel==0.46.3)"),
    ],
)  # fmt: skip
def test_a_failed_install_says_why_and_removes_what_it_built(tmp_path, installer, tamper, words):
    target, wheels = where(tmp_path)
    if tamper:
        (wheels / "numpy-2.5.5-py3-none-any.whl").write_bytes(TAMPERED)
    with pytest.raises(EngineInstallError) as failed:
        install(target, wheels, PYTHON, run=installer, sync=noop)
    assert words in str(failed.value) and failed.value.exit_code == 5
    assert not target.exists()


def damage(target: Path, how: str) -> str:
    """Change an installed engine as ``how`` says; return the words its inspection must find."""
    site, python, receipt = target / SITE_PACKAGES, target / "bin" / "python", target / RECEIPT
    if how == "version":
        shutil.rmtree(next(site.glob("numpy-*.dist-info")))
        dist_info(site, "numpy", "2.6.0")
        return "1 package at another version (numpy 2.6.0 instead of 2.5.5)"
    if how == "extra":
        dist_info(site, "wheel", "0.46.3")
        return "1 package the lock does not name (wheel==0.46.3)"
    if how in ("relinked", "unlinked"):
        led = os.path.realpath(python)
        python.unlink()
        if how == "unlinked":
            return f"its interpreter {python} is gone (it led to {led})"
        python.symlink_to("/bin/sh")
        return f"its interpreter {python} now leads to {os.path.realpath('/bin/sh')}, not to the {led} it was"
    if how == "other lock":
        receipt.write_bytes(Receipt("0" * 64, "3.14.9", os.path.realpath(python)).data())
        return f"it was installed from another lock (SHA-256 {'0' * 64})"
    if how == "linked receipt":
        receipt.rename(target.parent / "moved.json")
        receipt.symlink_to(target.parent / "moved.json")
        return f"its receipt {receipt} cannot be read"
    receipt.write_text('{"schema": 1}\n')
    return f"its receipt {receipt} is not one Voices wrote"


@pytest.mark.parametrize("how", ["version", "extra", "relinked", "unlinked", "other lock", "linked receipt", "receipt"])
def test_an_engine_that_differs_from_its_lock_is_refused_and_left_as_it_is(tmp_path, how):
    target, wheels = where(tmp_path)
    install(target, wheels, PYTHON, run=FakeInstaller(), sync=noop)
    words = damage(target, how)
    report = inspect_engine(target)
    assert report.state == "damaged" and any(words in problem for problem in report.problems), report.problems
    before, installer = tree(tmp_path), FakeInstaller()

    with pytest.raises(EngineInstallError) as refused:
        install(target, wheels, PYTHON, run=installer, sync=noop)

    if how in ("linked receipt", "receipt"):
        assert str(refused.value).startswith(f"The path {target} cannot be verified as a Voices speech engine: ")
        assert f"Voices leaves it in place: inspect {target} and its owner" in str(refused.value)
        assert f"remove {target}" not in str(refused.value)
    else:
        assert str(refused.value).startswith(f"The speech engine at {target} does not match its lock: ")
        assert f"stop the service, remove {target}, then run `voices engine install --wheelhouse" in str(refused.value)
    assert words in str(refused.value)
    assert installer.calls == [] and tree(tmp_path) == before


@pytest.mark.parametrize(
    ("installer", "found"),
    [
        (FakeInstaller(version="3.14.8"), "cpython 3.14.8"), (FakeInstaller(version="3.15.2"), "cpython 3.15.2"),
        (FakeInstaller(abiflags="t"), "cpython 3.14.9t"), (FakeInstaller(implementation="pypy"), "pypy 3.14.9"),
    ],
)  # fmt: skip
def test_only_cpython_3_14_9_a_regular_build_is_used_known_before_anything_is_made(tmp_path, installer, found):
    target, wheels = where(tmp_path)
    with pytest.raises(InvalidInputError) as refused:
        install(target, wheels, PYTHON, run=installer, sync=noop)
    assert str(refused.value) == (
        f"The speech engine f-5151 needs CPython 3.14.9, a regular build, which its lock's wheels are made for; "
        f"{PYTHON} is {found}."
    )
    assert installer.steps == ["probe"] and not target.exists()


def test_an_interpreter_that_cannot_run_or_answer_is_refused(tmp_path):
    target, wheels = where(tmp_path)
    text = tmp_path / "python"
    text.write_text("not an interpreter")
    with pytest.raises(InvalidInputError, match="is not an interpreter this user can run"):
        install(target, wheels, text, run=FakeInstaller(), sync=noop)
    mute = FakeInstaller(fail={"probe": Ran(0, "Python 3.14.9\n", "")})
    with pytest.raises(InvalidInputError, match="did not answer as a Python interpreter"):
        install(target, wheels, PYTHON, run=mute, sync=noop)
    assert not target.exists()


def test_a_wheelhouse_lacking_any_pin_is_refused_naming_each_before_anything_is_made(tmp_path):
    target, wheels = where(tmp_path)
    for name in ("numpy-2.5.5-py3-none-any.whl", "torch-2.15.0+cu132-py3-none-any.whl"):
        (wheels / name).unlink()
    (wheels / "scipy-1.18.1-py3-none-any.whl").rename(wheels / "scipy-1.18.0-py3-none-any.whl")
    installer = FakeInstaller()
    with pytest.raises(InvalidInputError) as refused:
        install(target, wheels, PYTHON, run=installer, sync=noop)
    assert str(refused.value) == (
        f"The wheelhouse {wheels} lacks a wheel for 3 of the lock's 109 packages: numpy==2.5.5, scipy==1.18.1, "
        "torch==2.15.0+cu132."
    )
    assert installer.calls == [] and not target.exists()
    with pytest.raises(InvalidInputError, match="is not an absolute path"):
        install(Path("engine"), wheels, PYTHON, run=installer, sync=noop)


def test_two_installs_into_one_folder_take_turns_the_second_refused_at_once(tmp_path):
    target, wheels = where(tmp_path)
    second: list[str] = []

    def meanwhile() -> None:
        with pytest.raises(EngineInstallError) as refused:
            install(target, wheels, PYTHON, run=FakeInstaller(), sync=noop)
        second.append(str(refused.value))

    done = install(target, wheels, PYTHON, run=FakeInstaller(before={"install": meanwhile}), sync=noop)
    assert done.report.state == "installed"
    assert second == [f"Another `voices engine install` is installing into {target.parent}; let it finish first."]


def test_engine_install_on_the_mac_refuses_in_plain_words(monkeypatch, tmp_path):
    installer = FakeInstaller()
    monkeypatch.setattr(cli_engine, "current_home", lambda: "mac")
    monkeypatch.setattr(cli_engine, "_run", installer)
    status, doc = run("engine", "install", "--wheelhouse", str(tmp_path), "--python", sys.executable)
    assert status == 2 and doc["error"]["code"] == "wrong_home"
    assert "On this Mac the engine is MLX inside this Voices install" in doc["error"]["message"]
    assert installer.calls == []


def test_engine_install_on_a_spark_builds_the_one_engine_the_service_uses_and_then_finds_it(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("VOICES_LIBRARY", raising=False)
    monkeypatch.setattr(cli_engine, "current_home", lambda: "spark")
    monkeypatch.setattr(cli_engine, "_run", FakeInstaller())
    wheels = wheelhouse(tmp_path / "wheels")

    status, doc = run("engine", "install", "--wheelhouse", str(wheels), "--python", sys.executable)

    engine = home / ".local/share/voices/engines/f-5151-d72545d4dfa8"
    assert (status, doc["outcome"], doc["replaced_unfinished"]) == (0, "installed", False)
    assert {key: doc["engine"][key] for key in ("path", "python", "state", "interpreter", "problems")} == {
        "path": str(engine), "python": str(engine / "bin/python"), "state": "installed",
        "interpreter": os.path.realpath(sys.executable), "problems": [],
    }  # fmt: skip
    assert doc["engine"]["packages"] == {"locked": 109, "installed": 109, "missing": [], "unexpected": [],
                                         "other_versions": []}  # fmt: skip
    assert SparkPlaces.default().python == engine / "bin/python"  # The service's worker runs on what was built.
    status, lines = said("engine", "install", "--wheelhouse", str(wheels), "--python", sys.executable)
    assert (status, lines) == (0, [f"The speech engine f-5151 is already installed at {engine} as its lock names; "
                                   "nothing changed."])  # fmt: skip
