"""The one place that decides which native home this process runs in.

Voices is whole on each of two machines, and the machine decides the home:
there is no switch, override or fallback to another machine. Behavior that
differs per home branches on `current_home()` and nothing else.
"""

import platform
import sys
from typing import Literal

from voices.domain.errors import UnsupportedHomeError

Home = Literal["mac", "spark"]

_HOMES: dict[tuple[str, str], Home] = {
    ("darwin", "arm64"): "mac",
    ("linux", "aarch64"): "spark",
}


def home_for(system: str, machine: str) -> Home:
    """Map an operating system (`sys.platform`) and CPU (`platform.machine()`) to its home, or refuse."""
    home = _HOMES.get((system, machine))
    if home is None:
        raise UnsupportedHomeError(
            f"Voices runs on an Apple Silicon Mac or a DGX Spark (Linux aarch64), not on {system} {machine}."
        )
    return home


def current_home() -> Home:
    """Return this machine's home from this interpreter's platform and CPU; refuse any other machine."""
    return home_for(sys.platform, platform.machine())
