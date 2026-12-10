"""A made-up cgroup2 mount and ``/proc`` for the DGX Spark custody tests, on this Mac's disk.

Each cgroup is a directory holding ``cgroup.procs``, ``cgroup.events`` and ``cgroup.kill``; :meth:`Tree.sync` writes
every ``populated`` as the kernel would, from the members in and below it. ``/proc/self/mountinfo`` names the made-up
root as the whole cgroup2 hierarchy on its real device, and ``/proc/<pid>/{cgroup,status}`` say where a process is and
whether ``no_new_privs`` is set. The real :class:`~voices.spark.custody.seam.Kernel` reads it all; :class:`TreeKernel`
also logs every read and kill in order, and a kill empties the branches whose processes ``mortal`` says die of it.
"""

import os
from collections.abc import Callable
from pathlib import Path

from voices.spark.custody.seam import Absent, Kernel, Unreadable, place

UID = 1001
BOOT = "6f1c2a4e-8b3d-4e5f-9a7b-0c1d2e3f4a5b"
EARLIER_BOOT = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


class TreeKernel(Kernel):
    """The real kernel seam on a :class:`Tree`, logging what custody reads and kills, in order."""

    def __init__(self, tree: "Tree") -> None:
        super().__init__(UID, cgroup_root=tree.root, proc=tree.proc, clock=lambda: tree.clock)
        self.tree = tree
        self.events: list[tuple[str, str]] = []

    def members(self, branch: str = "") -> tuple[int, ...] | Absent | Unreadable:
        self.events.append(("members", branch))
        return super().members(branch)

    def populated(self, branch: str = "") -> bool | Absent | Unreadable:
        self.events.append(("populated", branch))
        return super().populated(branch)

    def kill(self, branch: str) -> Absent | Unreadable | None:
        self.events.append(("kill", branch))
        answer = super().kill(branch)
        if answer is None:
            self.tree.killed(branch)
        return answer

    def make(self, branch: str) -> None:
        super().make(branch)
        self.tree.cgroup(branch)  # The kernel gives a new cgroup its interface files.

    def remove(self, branch: str) -> None:
        folder = self.tree.path(branch)
        if (folder / "cgroup.procs").read_bytes().strip():
            raise OSError(16, "Device or resource busy")
        for name in ("cgroup.procs", "cgroup.events", "cgroup.kill"):
            (folder / name).unlink(missing_ok=True)
        super().remove(branch)


class Tree:
    """``C`` of user ``UID`` on a made-up cgroup2 mount under ``base``, with its ``/proc``."""

    def __init__(self, base: Path) -> None:
        self.root = base / "cgroup"
        self.proc = base / "proc"
        self.c = self.root / place(UID)
        self.c.mkdir(parents=True)
        (self.proc / "self").mkdir(parents=True)
        (self.proc / "sys/kernel/random").mkdir(parents=True)
        self.clock = 1000.0
        self.mortal: set[str] = set()  # Branches whose processes die when killed.
        self.on_kill: Callable[[str], None] | None = None
        self.fixed: set[Path] = set()  # Files a test wrote by hand, which sync() leaves alone.
        self.mount()
        self.boot(BOOT)
        self.kernel = TreeKernel(self)
        self.cgroup("")

    def mount(self, *, kind: str = "cgroup2", view: str = "/", device: int | None = None) -> None:
        """Write this process's mount table: the root as ``kind`` of hierarchy ``view`` on ``device``."""
        dev = os.stat(self.root).st_dev if device is None else device
        lines = [
            "22 1 0:21 / /proc rw,nosuid,nodev,noexec,relatime shared:5 - proc proc rw",
            f"31 22 {os.major(dev)}:{os.minor(dev)} {view} {self.root} rw,nosuid,nodev,noexec,relatime shared:9 - "
            f"{kind} cgroup2 rw,nsdelegate,memory_recursiveprot",
        ]
        (self.proc / "self/mountinfo").write_text("\n".join(lines) + "\n")

    def boot(self, boot_id: str) -> None:
        (self.proc / "sys/kernel/random/boot_id").write_text(boot_id + "\n")

    def path(self, branch: str = "") -> Path:
        return self.c / branch if branch else self.c

    def cgroup(self, branch: str, *members: int) -> Path:
        """Make ``C/branch``, and any branch above it, with ``branch`` holding exactly ``members``."""
        path = self.path(branch)
        path.mkdir(parents=True, exist_ok=True)
        for folder in (path, *[parent for parent in path.parents if self.c in (parent, *parent.parents)]):
            for name in ("cgroup.procs", "cgroup.kill"):
                (folder / name).touch()
        (path / "cgroup.procs").write_text("".join(f"{member}\n" for member in members))
        self.sync()
        return path

    def write(self, branch: str, name: str, data: bytes) -> Path:
        """Put ``data`` in one file of ``C/branch`` by hand; sync() leaves it so."""
        path = self.path(branch) / name
        path.unlink(missing_ok=True)
        path.write_bytes(data)
        self.fixed.add(path)
        return path

    def link(self, branch: str, name: str) -> None:
        """Make one file of ``C/branch`` a symlink to a copy of itself."""
        path = self.path(branch) / name
        target = path.with_name(f"{name}.real")
        path.rename(target)
        path.symlink_to(target)
        self.fixed.add(path)

    def sync(self) -> None:
        """Write every ``populated`` from the members in and below each cgroup, as the kernel keeps it."""
        if self.c.is_dir():
            self._sync(self.c)

    def killed(self, branch: str) -> None:
        if branch in self.mortal:
            for procs in self.path(branch).rglob("cgroup.procs"):
                if procs not in self.fixed:
                    procs.write_text("")
            self.sync()
        if self.on_kill is not None:
            self.on_kill(branch)

    def process(self, pid: int | str, branch: str | None, *, no_new_privs: bool = True, threads: int = 1) -> None:
        """Write ``/proc/<pid>``: in ``C/branch`` (or, given a path with a leading /, there), threads and the flag."""
        folder = self.proc / str(pid)
        folder.mkdir(exist_ok=True)
        where = branch if branch is not None and branch.startswith("/") else self.kernel.path(branch or "")
        (folder / "cgroup").write_text(f"0::{where}\n")
        status = f"Name:\tpython3\nThreads:\t{threads}\nNoNewPrivs:\t{int(no_new_privs)}\n"
        (folder / "status").write_text(status)

    def _sync(self, path: Path) -> bool:
        procs = path / "cgroup.procs"
        populated = procs.is_file() and not procs.is_symlink() and bool(procs.read_bytes().strip())
        for child in sorted(path.iterdir()):
            if child.is_dir() and not child.is_symlink():
                populated = self._sync(child) or populated
        events = path / "cgroup.events"
        if events not in self.fixed:
            events.write_text(f"populated {int(populated)}\nfrozen 0\n")
        return populated
