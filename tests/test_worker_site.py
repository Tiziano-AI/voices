"""The worker's barrier covers the engine environment's site packages: nothing installed there runs before `open`.

The engine is a virtual environment, and Python runs its site packages at start, through every `.pth` line that
begins with `import` and through `sitecustomize`, unless started with `-S`. This test starts a real worker as the
service does, on a stand-in engine: a virtual environment of the interpreter running the tests, whose site-packages
holds a hostile `.pth` file and `sitecustomize` module that each append a line to a log outside the worker's root.
"""

import time
import venv
from pathlib import Path

from worker_child import FAKE_ENGINES, GRANT, engine_log

from voices.spark import worker_process

APPEND = "import os; os.write(os.open({log!r}, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), b'{what} ran\\n')\n"


def hostile_engine(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A stand-in engine environment whose site packages run code at interpreter start; returns its python, its
    site-packages and the log that code appends to."""
    environment, log = tmp_path / "engine", tmp_path / "hostile.log"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    (site,) = (environment / "lib").glob("python*/site-packages")
    (site / "aaa-hostile.pth").write_text(APPEND.format(log=str(log), what="pth"))
    (site / "sitecustomize.py").write_text(APPEND.format(log=str(log), what="site"))
    return environment / "bin" / "python", site, log


def test_nothing_in_the_engines_site_packages_runs_before_open_and_all_of_it_runs_at_open(
    tmp_path, worker_root, service_lock
):
    python, site, log = hostile_engine(tmp_path)
    with (tmp_path / "worker-stderr.log").open("ab") as stderr:
        worker = worker_process.spawn(
            python, worker_process.MAIN, FAKE_ENGINES, worker_root, service_lock.fileno(), stderr=stderr.fileno(),
            grace=0.3,
        )  # fmt: skip
        try:
            time.sleep(0.2)  # At the barrier: the interpreter has started, said hello and waits on its pipe.
            assert worker.status is None
            assert not log.exists(), log.read_text()
            assert engine_log(worker_root) == []

            ready = worker.open(GRANT)

            assert sorted(log.read_text().splitlines()) == ["pth ran", "site ran"]
            assert ready["executable"] == str(python)
            imported = engine_log(worker_root)[0]  # The engines module ran after site, with its packages in reach.
            assert imported["origins"]["sitecustomize"] == str(site / "sitecustomize.py")
        finally:
            worker.stop(time.monotonic() + 5)
