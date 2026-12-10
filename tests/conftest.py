"""Shared fixtures: the CLI's model commands run on a fake engine instead of MLX, publications skip the flush, and
DGX Spark worker children and lanes never outlive their test."""

import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from custody_lane_rig import LaneRig
from fakes.engine import FakeEngine
from spark_cli_rig import FakeSystemd, spark_home
from worker_child import WorkerChild, make_root

from voices import cli_json
from voices.spark.custody import worker_pipe
from voices.spark.custody.launch import Launch
from voices.spark.custody.worker_pipe import WorkerPipe
from voices.spark.grant import ServiceLock, SparkState, new_grant
from voices.spark.worker_root import prepare_root
from voices.store import durable

ROGUE = Path(__file__).parent / "fakes" / "rogue_worker.py"
MAC_ONLY_TESTS = [
    "test_alignment.py",
    "test_alignment_model_selection.py",
    "test_engine_seam.py",
    "test_mlx_qwen.py",
    "test_mlx_stt.py",
    "test_reference_decoder_cache.py",
    "test_render_provenance.py",
    "test_transcription.py",
]
if sys.platform != "darwin":
    collect_ignore = MAC_ONLY_TESTS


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
def spark(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeSystemd:
    """A DGX Spark home under `tmp_path/home` whose systemd and listener are stand-ins (see `spark_cli_rig.py`)."""
    return spark_home(monkeypatch, tmp_path)


@pytest.fixture
def rogue_rig(tmp_path: Path) -> Iterator[LaneRig]:
    """The parts a worker is started from, as in `custody_lane_rig.py`; whatever it started is killed at the end."""
    rig = LaneRig(tmp_path)
    yield rig
    rig.close()


@pytest.fixture
def rogue(rogue_rig: LaneRig) -> Iterator[Callable[[dict[str, Any]], WorkerPipe]]:
    """Start `fakes/rogue_worker.py` as the service starts a worker, through its launch and pipes, doing what its plan
    says; returns the service's pipe to it, and closes every pipe at the end."""
    pipes: list[WorkerPipe] = []

    def start(plan: dict[str, Any]) -> WorkerPipe:
        rig = rogue_rig
        prepare_root(rig.root)
        (rig.root / "rogue-worker.json").write_text(json.dumps(plan))
        launch = Launch(new_grant(), rig.tree.kernel, exit=rig.exit, popen=rig.popen)
        assert launch.admit()
        pipe = worker_pipe.start(launch, replace(rig.setup, main=ROGUE))
        pipes.append(pipe)
        return pipe

    yield start
    for pipe in pipes:
        pipe.close()
