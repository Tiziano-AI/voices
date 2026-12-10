"""Shared fixtures: the CLI's model commands run on a fake engine instead of MLX, publications skip the flush, and
DGX Spark worker children never outlive their test."""

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fakes.engine import FakeEngine
from worker_child import WorkerChild, make_root

from voices import cli_json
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
