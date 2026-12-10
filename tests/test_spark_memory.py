"""The DGX Spark's memory figures: read whole from the kernel's files or refused, and pressure said in plain words."""

from pathlib import Path

import pytest

from voices.domain.errors import MemoryReadingError
from voices.spark.memory import GIB, HOST_FLOOR, MemoryProbe, MemoryReading, ask_need, pressure, start_need

MEMINFO = "MemTotal:       127535184 kB\nMemFree:         1000000 kB\nMemAvailable:   104857600 kB\n"
VMSTAT = "nr_free_pages 250000\noom_kill 2\npswpin 7\npswpout 11\n"


def proc(tmp_path: Path, meminfo: str = MEMINFO, vmstat: str = VMSTAT) -> Path:
    (tmp_path / "meminfo").write_text(meminfo)
    (tmp_path / "vmstat").write_text(vmstat)
    return tmp_path


def test_the_probe_reads_total_and_available_in_bytes_and_the_kernels_counts(tmp_path: Path):
    reading = MemoryProbe(proc(tmp_path)).read()
    assert reading == MemoryReading(127535184 * 1024, 100 * GIB, oom_kills=2, swapped_out=11)


@pytest.mark.parametrize(
    ("meminfo", "vmstat"),
    [
        ("MemTotal: 100 kB\n", VMSTAT),
        (MEMINFO.replace("kB", "MB"), VMSTAT),
        ("MemTotal: 100 kB\nMemAvailable: 200 kB\n", VMSTAT),
        (MEMINFO, "oom_kill 2\n"),
        (MEMINFO, "oom_kill -1\npswpout 3\n"),
    ],
    ids=["no_available", "other_unit", "available_above_total", "no_swap_count", "negative_count"],
)
def test_a_kernel_file_that_does_not_read_whole_is_refused(tmp_path: Path, meminfo: str, vmstat: str):
    with pytest.raises(MemoryReadingError, match="memory figures"):
        MemoryProbe(proc(tmp_path, meminfo, vmstat)).read()


def test_a_missing_kernel_file_is_refused(tmp_path: Path):
    with pytest.raises(MemoryReadingError, match="memory figures"):
        MemoryProbe(tmp_path).read()


def test_needs_add_torch_once_to_the_load_peaks():
    assert start_need("align") == round(0.33 * GIB) + round(4.15 * GIB)
    assert ask_need(frozenset(("design", "base"))) == round(0.33 * GIB) + round(9.09 * GIB) + round(7.68 * GIB)


def test_pressure_is_an_oom_kill_a_swap_out_or_less_than_the_hosts_floor_free():
    calm = MemoryReading(128 * GIB, 60 * GIB, oom_kills=3, swapped_out=5)
    assert pressure(calm, calm) is None
    assert pressure(calm, MemoryReading(128 * GIB, 60 * GIB, 4, 5)) == (
        "the system ran out of memory and the kernel ended a process"
    )
    assert pressure(calm, MemoryReading(128 * GIB, 60 * GIB, 3, 6)) == "the system started swapping memory to disk"
    assert pressure(calm, MemoryReading(128 * GIB, HOST_FLOOR, 3, 5)) is None
    assert pressure(calm, MemoryReading(128 * GIB, 12 * GIB, 3, 5)) == (
        "only 12.0 GiB of memory is free, below the 16.0 GiB the host keeps free"
    )
