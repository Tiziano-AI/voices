"""The engine install's real processes, offline and bounded: the runner's own child process, and this interpreter's
real ``venv`` and ``pip`` installing a hand-made one-wheel lock, standing in for CPython 3.14.9 and ``f-5151``.
``test_engine_env.py`` holds the install's decisions, on the stand-in installer."""

import hashlib
import os
import sys
import zipfile
from base64 import urlsafe_b64encode
from pathlib import Path

import pytest
from custody_lane_rig import alive, eventually
from fakes.engine_installer import tree

from voices.domain.errors import EngineInstallError
from voices.spark import engine_env, engine_install
from voices.spark.engine_env import parse_lock
from voices.spark.engine_install import Ran, install, run_installer

PYTHON = Path(sys.executable)


def noop() -> None:
    """Stands in for flushing the disk."""


def test_the_runner_hands_a_child_exactly_its_environment_its_folder_and_literal_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICES_TEST_TOKEN", "not for the installer")
    env = {"PATH": "/usr/bin:/bin", "ONLY": "this"}
    assert run_installer(["/usr/bin/env"], env, tmp_path, 30) == Ran(0, "PATH=/usr/bin:/bin\nONLY=this\n", "")
    assert run_installer(["/bin/pwd"], env, tmp_path, 30).stdout == f"{os.path.realpath(tmp_path)}\n"
    assert run_installer(["/bin/echo", "$HOME; echo hi"], env, tmp_path, 30).stdout == "$HOME; echo hi\n"
    with pytest.raises(EngineInstallError, match="Cannot run /nonexistent/python: No such file or directory"):
        run_installer(["/nonexistent/python"], env, tmp_path, 30)


def test_a_step_that_overruns_is_ended_with_every_process_it_started(tmp_path):
    pid = tmp_path / "grandchild"
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid)!r}, 'w').write(str(child.pid))\ntime.sleep(60)\n"
    )
    with pytest.raises(EngineInstallError, match=r"did not finish within 2 s, so Voices stopped it\."):
        run_installer([sys.executable, "-I", "-c", script], {"PATH": "/usr/bin:/bin"}, tmp_path, 2.0)
    assert pid.exists(), "the step did not start its own child in time"
    eventually(lambda: not alive(int(pid.read_text())))


def hand_made_wheel(folder: Path) -> Path:
    """A pure-Python wheel ``demo_pkg 1.0``, as the wheel format lays one out."""
    files = {
        "demo_pkg/__init__.py": b"VALUE = 1\n",
        "demo_pkg-1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: demo-pkg\nVersion: 1.0\n",
        "demo_pkg-1.0.dist-info/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: hand\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
    }
    digest = {
        path: urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode() for path, data in files.items()
    }
    record = "".join(f"{path},sha256={digest[path]},{len(data)}\n" for path, data in files.items())
    wheel = folder / "demo_pkg-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)
        archive.writestr("demo_pkg-1.0.dist-info/RECORD", record + "demo_pkg-1.0.dist-info/RECORD,,\n")
    return wheel


def test_this_interpreters_real_venv_and_pip_install_exactly_a_lock_and_refuse_a_wheel_of_another_hash(
    tmp_path, monkeypatch
):
    """Real processes, offline: this test's interpreter stands for CPython 3.14.9 and a one-wheel lock for f-5151."""
    version = ".".join(map(str, sys.version_info[:3]))
    monkeypatch.setattr(engine_env, "PYTHON_VERSION", version)
    monkeypatch.setattr(engine_install, "PYTHON_VERSION", version)
    monkeypatch.setattr(
        engine_env, "SITE_PACKAGES", Path("lib") / f"python{version.rsplit('.', 1)[0]}" / "site-packages"
    )
    wheels, target = tmp_path / "wheels", tmp_path / "engines" / "f-5151-test"
    wheels.mkdir()
    sha256 = hashlib.sha256(hand_made_wheel(wheels).read_bytes()).hexdigest()
    other, locked = tmp_path / "other.txt", tmp_path / "lock.txt"
    other.write_text(f"demo-pkg==1.0 --hash=sha256:{'0' * 64}\n")
    locked.write_text(f"demo-pkg==1.0 --hash=sha256:{sha256}\n")

    with pytest.raises(EngineInstallError, match="DO NOT MATCH THE HASHES"):
        install(target, wheels, PYTHON, lock=parse_lock(other.read_bytes(), other), sync=noop)
    assert not target.exists()

    before = tree(tmp_path)
    done = install(target, wheels, PYTHON, lock=parse_lock(locked.read_bytes(), locked), sync=noop)
    assert (done.outcome, done.report.packages) == ("installed", (("demo-pkg", "1.0"),))  # pip removed itself.
    assert tree(tmp_path, without=target) == before
    ran = run_installer(
        [str(done.report.python), "-I", "-c", "import demo_pkg; print(demo_pkg.VALUE)"], {}, tmp_path, 30
    )
    assert ran == Ran(0, "1\n", "")


def test_real_pip_ignores_global_find_links_under_installer_environment(tmp_path):
    """Even with ``--isolated --no-index``, pip reads global config unless ``PIP_CONFIG_FILE=/dev/null`` is set."""
    probe_venv = tmp_path / "venv"
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    env = engine_install.installer_environment(scratch)
    assert env["PIP_CONFIG_FILE"] == os.devnull
    created = run_installer([str(PYTHON), "-I", "-m", "venv", str(probe_venv)], env, scratch, 60)
    assert created.status == 0, created.stderr
    global_cfg = tmp_path / "global-pip.conf"
    global_cfg.write_text("[global]\nfind-links = https://example.invalid/wheels\n")
    script = (
        "import json, sys\n"
        "from pip._internal import configuration\n"
        "from pip._internal.commands.install import InstallCommand\n"
        "configuration.get_configuration_files = lambda: {\n"
        "    configuration.Kind.GLOBAL: [sys.argv[1]],\n"
        "    configuration.Kind.USER: [],\n"
        "    configuration.Kind.SITE: [],\n"
        "}\n"
        "opts, _ = InstallCommand('install', 'd').parse_args(\n"
        "    ['--isolated', '--no-index', '--find-links', sys.argv[2]]\n"
        ")\n"
        "print(json.dumps(opts.find_links))\n"
    )
    ran = run_installer(
        [str(probe_venv / "bin" / "python"), "-I", "-c", script, str(global_cfg), str(tmp_path / "wheels")],
        env,
        scratch,
        30,
    )
    assert ran.status == 0, ran.stderr
    assert ran.stdout.strip() == f'["{tmp_path / "wheels"}"]'
