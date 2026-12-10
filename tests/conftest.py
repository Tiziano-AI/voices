"""Shared fixtures: the CLI's model commands run on a fake engine instead of MLX, and publications skip the flush."""

import pytest
from fakes.engine import FakeEngine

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
