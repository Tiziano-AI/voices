"""The machine decides the home; nothing else can select or override it."""

import platform
import sys
from types import SimpleNamespace

import pytest

from voices import home
from voices.domain.errors import UnsupportedHomeError


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [("darwin", "arm64", "mac"), ("linux", "aarch64", "spark")],
)
def test_each_native_machine_has_exactly_its_home(system, machine, expected):
    assert home.home_for(system, machine) == expected


@pytest.mark.parametrize(
    ("system", "machine"),
    [
        ("darwin", "x86_64"),  # an Intel Mac, or Python under Rosetta: no MLX
        ("linux", "x86_64"),
        ("linux", "arm64"),  # Linux names this CPU aarch64; another spelling is another machine
        ("win32", "AMD64"),
        ("Darwin", "arm64"),  # sys.platform is lower case; uname spellings are not accepted
    ],
)
def test_every_other_machine_is_refused_with_a_product_error(system, machine):
    with pytest.raises(UnsupportedHomeError, match="Apple Silicon Mac or a DGX Spark") as raised:
        home.home_for(system, machine)
    assert raised.value.code == "unsupported_home"
    assert f"{system} {machine}" in str(raised.value)


def test_current_home_reads_this_interpreter_and_its_machine(monkeypatch):
    assert home.current_home() == home.home_for(sys.platform, platform.machine())
    # Replace only the home's own view of the machine; the test process keeps its real platform.
    monkeypatch.setattr(home, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(home, "platform", SimpleNamespace(machine=lambda: "aarch64"))
    assert home.current_home() == "spark"
    monkeypatch.setattr(home, "platform", SimpleNamespace(machine=lambda: "x86_64"))
    with pytest.raises(UnsupportedHomeError):
        home.current_home()
