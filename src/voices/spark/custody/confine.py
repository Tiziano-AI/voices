"""The worker's first act on the DGX Spark: place itself in its grant's cgroup and confine itself, before any site or
engine code runs.

The service starts the worker as ``python -I -B -S <main.py> ... <fd> <cgroup>``, with ``fd`` open on that cgroup's
``cgroup.procs``. :func:`place_self_and_confine` checks the interpreter was started isolated, writes this process's id
through ``fd`` (the kernel then moves it into the cgroup), and, while it is still the only thread, sets
``no_new_privs``; then it checks the kernel's records show both. The service believes none of it until it has read
the same records itself. With no Voices package on its path, the worker loads this file by path: it imports only the
standard library and runs on the engine environment's CPython 3.14. Any failure raises :class:`ConfinementError`, and
the worker then exits 2 before it says ``hello``.
"""

import os
import sys
from collections.abc import Callable

PR_SET_NO_NEW_PRIVS = 38


class ConfinementError(Exception):
    """The worker could not place or confine itself."""


def set_no_new_privs() -> None:
    """``prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)`` for the calling thread, which must be the process's only one."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def place_self_and_confine(
    cgroup_fd: int, cgroup: str, *, proc: str = "/proc", no_new_privs: Callable[[], None] = set_no_new_privs
) -> None:
    """Write this process into ``cgroup`` through ``cgroup_fd`` (closed after), then set ``no_new_privs`` and check
    that ``/proc/self`` shows one thread, the flag and exactly ``cgroup``. ``cgroup`` is named from the cgroup2 mount's
    root with a leading /, as ``/proc/self/cgroup`` names it."""
    flags = sys.flags
    if not (flags.isolated and flags.dont_write_bytecode and flags.no_site):
        raise ConfinementError("the worker must be started with python -I -B -S")
    try:
        written = os.write(cgroup_fd, str(os.getpid()).encode())
    finally:
        os.close(cgroup_fd)
    if written != len(str(os.getpid())):
        raise ConfinementError("the worker's id was written into its cgroup only in part")
    if _status(proc, "Threads") != "1":
        raise ConfinementError("the worker runs more than one thread before it is confined")
    no_new_privs()
    if _status(proc, "NoNewPrivs") != "1":
        raise ConfinementError("no_new_privs is not set on the worker")
    with open(os.path.join(proc, "self", "cgroup"), encoding="utf-8") as handle:
        where = handle.read()
    if where != f"0::{cgroup}\n":
        raise ConfinementError(f"the kernel has the worker in {where.strip()!r}, not in {cgroup}")


def _status(proc: str, key: str) -> str | None:
    with open(os.path.join(proc, "self", "status"), encoding="utf-8") as handle:
        for line in handle:
            name, _, value = line.partition(":")
            if name == key:
                return value.strip()
    return None
