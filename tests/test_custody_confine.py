"""The worker's first act places it in its grant's cgroup and confines it, or it refuses to go on
(`voices.spark.custody.confine`). Each case is a real child, started as the service starts a worker and loading the
module by path as a worker with no Voices package must. This Mac has no /proc or prctl, so the kernel's records are
a made-up `/proc/self` the stand-in for `prctl` updates; on Linux the real `prctl` is checked too.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from voices.spark.custody import confine

CGROUP = "/user.slice/user-1001.slice/user@1001.service/app.slice/voices.service/worker-g"
CHILD = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("confine", sys.argv[1])
confine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(confine)
fd, cgroup, proc, takes = int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5] == "takes"

def no_new_privs():
    status = os.path.join(proc, "self", "status")
    if takes:
        with open(status) as handle:
            text = handle.read()
        with open(status, "w") as handle:
            handle.write(text.replace("NoNewPrivs:\\t0", "NoNewPrivs:\\t1"))

try:
    confine.place_self_and_confine(fd, cgroup, proc=proc, no_new_privs=no_new_privs)
except Exception as error:
    print(f"refused: {error}", flush=True)
    os._exit(2)
print("confined")
"""


def run(
    tmp_path: Path,
    *,
    flags: tuple[str, ...] = ("-I", "-B", "-S"),
    threads: int = 1,
    takes: bool = True,
    where: str = CGROUP,
) -> tuple[subprocess.CompletedProcess[str], str]:
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True, exist_ok=True)
    (proc / "self" / "status").write_text(f"Name:\tpython3\nThreads:\t{threads}\nNoNewPrivs:\t0\n")
    (proc / "self" / "cgroup").write_text(f"0::{where}\n")
    script = tmp_path / "child.py"
    script.write_text(CHILD)
    procs = tmp_path / "cgroup.procs"
    procs.write_text("")
    fd = os.open(procs, os.O_WRONLY | os.O_CLOEXEC)
    try:
        argv = [sys.executable, *flags, str(script), confine.__file__, str(fd), CGROUP, str(proc)]
        done = subprocess.run(
            [*argv, "takes" if takes else "ignored"], pass_fds=(fd,), capture_output=True, text=True, check=False
        )
    finally:
        os.close(fd)
    return done, procs.read_text()


def test_the_worker_writes_itself_into_its_cgroup_and_confines_itself(tmp_path: Path) -> None:
    done, written = run(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout == "confined\n"
    assert written.isdigit() and int(written) > 1  # Its own id, as the kernel reads it from cgroup.procs.


@pytest.mark.parametrize(
    ("options", "said"),
    [
        ({"flags": ("-I", "-B")}, "-I -B -S"),
        ({"flags": ()}, "-I -B -S"),
        ({"threads": 2}, "more than one thread"),
        ({"takes": False}, "no_new_privs is not set"),
        ({"where": CGROUP.replace("worker-g", "service")}, "not in"),
    ],
)
def test_a_worker_that_cannot_place_or_confine_itself_refuses_to_go_on(
    tmp_path: Path, options: dict[str, object], said: str
) -> None:
    done, _written = run(tmp_path, **options)
    assert done.returncode == 2
    assert said in done.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="prctl and /proc are Linux's")
def test_the_real_prctl_sets_no_new_privs_on_linux() -> None:
    script = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('confine', sys.argv[1])\n"
        "confine = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(confine)\n"
        "confine.set_no_new_privs()\n"
        "print([line for line in open('/proc/self/status') if line.startswith('NoNewPrivs')][0].strip())\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", script, confine.__file__], capture_output=True, text=True, check=True
    )
    assert done.stdout.split() == ["NoNewPrivs:", "1"]
