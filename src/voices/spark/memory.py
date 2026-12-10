"""What the DGX Spark's GPU worker needs in memory, and what the kernel says is free.

The Spark's GPU shares one unified memory with the CPU, so a model's footprint is read from the kernel, never
reserved: ``MemAvailable`` is what can still be taken without swapping. DGX keeps ``HOST_FLOOR`` free for the host
at every moment. Before asking for the GPU slot the lane compares a job's need with ``MemTotal``, because the shared
services the ask makes yield still hold their memory then; once admitted, and before each later load, it compares
the next step's need with ``MemAvailable``; while the worker loads or runs a call it watches for ``pressure``.

The figures are f-5151's on Spark B (``design`` calibrated from Spark B loopback qualification of the ``.clone()``
loader, 9.09 GiB; other roles retain their conservative ``shootout-02`` load peaks): a role's load peak is the drop in
``MemAvailable`` while it loads, which is above what it keeps after loading plus what a call adds, so a role needs
its load peak. Importing Torch costs ``TORCH_IMPORT`` once per worker.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, Protocol

from voices.domain.engine_contracts import Role
from voices.domain.errors import MemoryReadingError

GIB: Final = 1024**3
HOST_FLOOR: Final = 16 * GIB
TORCH_IMPORT: Final = round(0.33 * GIB)
LOAD_PEAK: Final[Mapping[Role, int]] = MappingProxyType(
    {
        "design": round(9.09 * GIB),
        "base": round(7.68 * GIB),
        "asr": round(8.60 * GIB),
        "align": round(4.15 * GIB),
    }
)
_MEMINFO: Final = ("MemTotal", "MemAvailable")
_VMSTAT: Final = ("oom_kill", "pswpout")


@dataclass(frozen=True, slots=True)
class MemoryReading:
    """One reading of the kernel's memory figures: bytes, and the counts of OOM kills and pages swapped out."""

    total: int
    available: int
    oom_kills: int
    swapped_out: int


class Memory(Protocol):
    """Where the lane reads memory: the kernel on a Spark, a stand-in in tests."""

    def read(self) -> MemoryReading: ...


class MemoryProbe:
    """Read ``meminfo`` and ``vmstat`` under ``proc_root`` (``/proc`` on Linux)."""

    def __init__(self, proc_root: Path = Path("/proc")) -> None:
        self.proc_root = proc_root

    def read(self) -> MemoryReading:
        """Return the current figures; raise :class:`MemoryReadingError` when the kernel's files do not read whole."""
        try:
            meminfo = (self.proc_root / "meminfo").read_text(encoding="ascii")
            vmstat = (self.proc_root / "vmstat").read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as error:
            raise MemoryReadingError(f"Voices cannot read this machine's memory figures: {error}.") from error
        sizes = _fields(meminfo, _MEMINFO, ":", "kB")
        counts = _fields(vmstat, _VMSTAT, None, None)
        if sizes is None or counts is None or not 0 <= sizes["MemAvailable"] <= sizes["MemTotal"] > 0:
            raise MemoryReadingError("Voices cannot read this machine's memory figures: the kernel's files are odd.")
        return MemoryReading(
            total=sizes["MemTotal"] * 1024,
            available=sizes["MemAvailable"] * 1024,
            oom_kills=counts["oom_kill"],
            swapped_out=counts["pswpout"],
        )


def _fields(text: str, names: tuple[str, ...], suffix: str | None, unit: str | None) -> dict[str, int] | None:
    """The named non-negative integers of a ``name[suffix] value [unit]`` file, or None when one is missing."""
    found: dict[str, int] = {}
    for line in text.splitlines():
        words = line.split()
        if len(words) != (2 if unit is None else 3) or (unit is not None and words[2] != unit):
            continue
        name = words[0].removesuffix(suffix) if suffix is not None and words[0].endswith(suffix) else words[0]
        if name in names and words[1].isdecimal():
            found[name] = int(words[1])
    return found if found.keys() == set(names) else None


def ask_need(roles: frozenset[Role]) -> int:
    """What a job's roles need at most, Torch included: checked against ``MemTotal`` before the slot is asked for."""
    return TORCH_IMPORT + sum(LOAD_PEAK[role] for role in roles)


def start_need(role: Role) -> int:
    """What starting a worker and loading its first role needs."""
    return TORCH_IMPORT + LOAD_PEAK[role]


def gib(size: int) -> str:
    """A size for a person: ``12.3 GiB``."""
    return f"{size / GIB:.1f} GiB"


def pressure(before: MemoryReading, now: MemoryReading) -> str | None:
    """Why the worker must stop now, in plain words, or None: the kernel killed a process for memory, swapped
    pages out, or less than ``HOST_FLOOR`` is free."""
    if now.oom_kills > before.oom_kills:
        return "the system ran out of memory and the kernel ended a process"
    if now.swapped_out > before.swapped_out:
        return "the system started swapping memory to disk"
    if now.available < HOST_FLOOR:
        return f"only {gib(now.available)} of memory is free, below the {gib(HOST_FLOOR)} the host keeps free"
    return None
