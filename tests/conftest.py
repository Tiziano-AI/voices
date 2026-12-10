"""Shared fixtures: the CLI's model commands run on a fake engine instead of MLX, publications skip the flush, and
DGX Spark worker children and lanes never outlive their test."""

import sys
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from fakes.engine import FakeEngine
from spark_cli_rig import FakeSystemd, spark_home
from spark_lane_rig import Rig
from worker_child import FAKE_ENGINES, WorkerChild, make_root

from voices import cli_json
from voices.domain.errors import VoicesError
from voices.spark import worker_process
from voices.spark.grant import ServiceLock, SparkState
from voices.spark.worker_process import MAIN, WorkerProcess
from voices.store import durable


@pytest.fixture(autouse=True)
def instant_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the drive flush behind every publication: no test process can see what a flush changes.

    `test_publication_effects` pins where each flush happens and runs the real one.
    """
    monkeypatch.setattr(durable, "_sync", lambda _fd: None)


@pytest.fixture
def fake_engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    """Make every CLI command in this test get one `FakeEngine` as its home engine."""
    engine = FakeEngine()
    monkeypatch.setattr(cli_json, "home_engine", lambda: engine)
    return engine


@pytest.fixture
def worker_root(tmp_path: Path) -> Path:
    """A private worker root with `calls/` and `refs/`."""
    return make_root(tmp_path)


@pytest.fixture
def spawn(worker_root: Path) -> Iterator[Callable[..., WorkerChild]]:
    """Start real worker children in `worker_root`; each is killed and reaped when the test ends."""
    children: list[WorkerChild] = []

    def start(**options: Any) -> WorkerChild:
        child = WorkerChild(worker_root, **options)
        children.append(child)
        return child

    yield start
    for child in children:
        child.kill()


@pytest.fixture
def service_lock(tmp_path: Path) -> Iterator[ServiceLock]:
    """The DGX Spark service's lock, taken in a private state folder under `tmp_path/state`."""
    state = SparkState(tmp_path / "state")
    state.prepare()
    lock = ServiceLock.try_take(state)
    assert lock is not None
    yield lock
    lock.close()


@pytest.fixture
def start_worker(
    worker_root: Path, service_lock: ServiceLock, tmp_path: Path
) -> Iterator[Callable[..., WorkerProcess]]:
    """Spawn workers as the service does, in `worker_root` with the service lock: the real `main.py` on the fake
    engines unless `main` or `engines` say otherwise, stderr in `tmp_path/worker-stderr.log` and a short grace.
    Each is stopped and reaped when the test ends."""
    started: list[WorkerProcess] = []
    with (tmp_path / "worker-stderr.log").open("ab") as stderr:

        def start(
            *, main: Path = MAIN, engines: Path = FAKE_ENGINES, grace: float = 0.3, **options: Any
        ) -> WorkerProcess:
            worker = worker_process.spawn(
                Path(sys.executable), main, engines, worker_root, service_lock.fileno(), stderr=stderr.fileno(),
                grace=grace, **options,
            )  # fmt: skip
            started.append(worker)
            return worker

        yield start
    for worker in started:
        with suppress(VoicesError):
            worker.stop(time.monotonic() + 5)


@pytest.fixture
def spark(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeSystemd:
    """A DGX Spark home under `tmp_path/home` whose systemd and listener are stand-ins (see `spark_cli_rig.py`)."""
    return spark_home(monkeypatch, tmp_path)


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    """One DGX Spark lane's host, state, lock, memory and clock under `tmp_path` (see `spark_lane_rig.py`)."""
    built = Rig(tmp_path)
    yield built
    built.close()
