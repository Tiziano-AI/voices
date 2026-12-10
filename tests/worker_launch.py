"""Start the real DGX Spark worker, `main.py`, unchanged and as the service starts it, on a machine with no cgroups.

Run as `<python> -I -B -S worker_launch.py <procs-file> <main.py> <engines.py> <procs-fd> <cgroup>`, with `procs-fd`
open for writing on the plain file `procs-file`. The worker confines itself before it says anything
(`voices.spark_worker.confine`) and believes only the kernel, which this Mac lacks; so this stands in for it alone:
`/proc/self/status` counts this process's threads and shows `no_new_privs` once libc's
`prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)` set it, and `/proc/self/cgroup` names `<cgroup>` only once this process's id
was written into `procs-file`, as writing to a cgroup's `cgroup.procs` moves a process there. Then `main.py` runs as
`__main__` with exactly the arguments the service gives it. Like the worker, this imports only the standard library.
"""

import builtins
import ctypes
import io
import os
import runpy
import sys
import threading


def main() -> None:
    procs, worker, cgroup = sys.argv[1], sys.argv[2], sys.argv[-1]
    no_new_privs = [0]
    real_open = builtins.open

    def record(name: str) -> str:
        if name == "status":
            return f"Name:\tpython3\nThreads:\t{threading.active_count()}\nNoNewPrivs:\t{no_new_privs[0]}\n"
        with real_open(procs, encoding="utf-8") as handle:
            placed = str(os.getpid()) in handle.read().split()
        return f"0::{cgroup if placed else '/user.slice'}\n"

    def kernel_open(file: object, *args: object, **kwargs: object) -> object:
        if file in ("/proc/self/status", "/proc/self/cgroup"):
            return io.StringIO(record(str(file).rsplit("/", 1)[1]))
        return real_open(file, *args, **kwargs)  # type: ignore[call-overload]

    class Libc:
        def __init__(self, *_: object, **__: object) -> None:
            pass

        def prctl(self, option: int, *values: int) -> int:
            if (option, values) != (38, (1, 0, 0, 0)):
                return -1
            no_new_privs[0] = 1
            return 0

    builtins.open = kernel_open  # type: ignore[assignment]
    ctypes.CDLL = Libc  # type: ignore[assignment, misc]
    sys.argv = [worker, *sys.argv[3:]]
    runpy.run_path(worker, run_name="__main__")


if __name__ == "__main__":
    main()
