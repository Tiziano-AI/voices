"""Shared fixtures: the CLI's model commands run on a fake engine instead of MLX."""

import pytest
from fakes.engine import FakeEngine

from voices import cli_json


@pytest.fixture
def fake_engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    """Make every CLI command in this test get one `FakeEngine` as its home engine."""
    engine = FakeEngine()
    monkeypatch.setattr(cli_json, "home_engine", lambda: engine)
    return engine
