"""The DGX Spark service's seam to the kernel: its place ``C``, process records, boot id and deliberate exit.

``C`` is ``user.slice/user-<uid>.slice/user@<uid>.service/app.slice/voices.service`` on ``/sys/fs/cgroup``.
``C/service`` holds the service and helpers, ``C/worker-<G>`` grant ``G``'s worker, ``C/.control`` stop-post.
Every read and write walks from the mount root without following symlinks or crossing mounts. Unreadable or
malformed records return :class:`Unreadable` (``transient=True`` for retryable OS errors); :class:`Absent` means
the kernel reported ENOENT inside a verified parent on the mount.
"""

import errno
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn

from voices.spark.grant import lasting
from voices.spark.slot_cli import GRANT

CGROUP_ROOT: Final = Path("/sys/fs/cgroup")
PROC: Final = Path("/proc")
UNIT: Final = "voices.service"
SERVICE: Final = "service"
CONTROL: Final = ".control"
EXIT_CUSTODY: Final = 70  # EX_SOFTWARE: custody can no longer be told for certain; systemd settles and restarts.
MAX_RECORD: Final = 1024 * 1024
_CHUNK: Final = 64 * 1024
_DIRECTORY: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_WRITE: Final = os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
_PID: Final = re.compile(rb"[1-9][0-9]{0,9}")
BOOT_ID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CGROUP_LINE: Final = re.compile(r"0::(/[^\n]*)\n")
_BOOTTIME: Final[int] = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)

Exit = Callable[[str], NoReturn]


def place(uid: int) -> str:
    """``C`` for user ``uid``, from the cgroup2 mount's root."""
    return f"user.slice/user-{uid}.slice/user@{uid}.service/app.slice/{UNIT}"


def worker_branch(grant: str) -> str:
    """The branch of ``C`` the worker of ``grant`` runs in."""
    if not GRANT.fullmatch(grant):
        raise ValueError(f"not a Voices grant id: {grant!r}")
    return f"worker-{grant}"


def boottime() -> float:
    """Seconds on the clock that counts from boot, suspend included (``CLOCK_BOOTTIME``); macOS has none, so a
    monotonic clock stands in there."""
    return time.clock_gettime(_BOOTTIME)


def die(reason: str) -> NoReturn:
    """Exit 70 at once via ``os._exit`` so systemd settles and restarts."""
    try:
        os.write(2, f"voices: {reason}. The service ends so that systemd settles its grant.\n".encode())
    finally:
        os._exit(EXIT_CUSTODY)


@dataclass(frozen=True, slots=True)
class Unreadable:
    """A kernel record that could not be read whole, or does not read as the kernel writes it. Never empty."""

    reason: str
    transient: bool = False


@dataclass(frozen=True, slots=True)
class Absent:
    """The kernel says this cgroup is not there, answering from its parent on the cgroup2 mount."""

    path: str


class Kernel:
    """``C`` for one user, the cgroup2 mount it is on, ``/proc``, and the boot-time clock."""

    def __init__(
        self,
        uid: int | None = None,
        *,
        cgroup_root: Path = CGROUP_ROOT,
        proc: Path = PROC,
        clock: Callable[[], float] = boottime,
    ) -> None:
        self.place = place(os.getuid() if uid is None else uid)
        self.root = cgroup_root
        self.proc = proc
        self.boottime = clock

    def path(self, branch: str = "") -> str:
        """``C`` or one branch under it, as ``/proc/<pid>/cgroup`` names it: from the mount's root, with a leading /."""
        return f"/{self.place}/{branch}" if branch else f"/{self.place}"

    def mounted(self) -> Unreadable | None:
        """None when this process's mount table has the cgroup root as a cgroup2 mount of the whole hierarchy, matching
        the opened root descriptor's device and mount id; otherwise why not."""
        opened = self._open_root()
        if isinstance(opened, Unreadable):
            return opened
        root_fd, _, _ = opened
        os.close(root_fd)
        here = self.cgroup_of()
        if isinstance(here, Unreadable):
            if self.proc == PROC:
                return here
        elif here == "/":
            return Unreadable(f"{self.root} is viewed from a rootless or containerized cgroup namespace")
        return None

    def members(self, branch: str = "") -> tuple[int, ...] | Absent | Unreadable:
        """The processes directly in ``C/branch`` (its ``cgroup.procs``), not those in branches below it."""
        data = self._read(branch, "cgroup.procs")
        if not isinstance(data, bytes):
            return data
        lines = _lines(data)
        if lines is None or any(_PID.fullmatch(line) is None for line in lines):
            return Unreadable(f"{self.path(branch)}/cgroup.procs does not read as a list of processes")
        return tuple(int(line) for line in lines)

    def populated(self, branch: str = "") -> bool | Absent | Unreadable:
        """Whether a live process is in ``C/branch`` or any branch below it (``populated`` of ``cgroup.events``)."""
        data = self._read(branch, "cgroup.events")
        if not isinstance(data, bytes):
            return data
        lines = _lines(data)
        pairs = [line.split(b" ") for line in lines] if lines is not None else []
        values = [pair[1] for pair in pairs if len(pair) == 2 and pair[0] == b"populated"]
        if lines is None or any(len(pair) != 2 for pair in pairs) or values not in ([b"0"], [b"1"]):
            return Unreadable(f"{self.path(branch)}/cgroup.events does not say whether it is populated")
        return values == [b"1"]

    def branches(self, branch: str = "") -> tuple[str, ...] | Absent | Unreadable:
        """The names of the cgroups directly under ``C/branch``, expected or not, sorted."""
        with self._directory(branch) as opened:
            if not isinstance(opened, tuple):
                return opened
            directory, _ = opened
            found: list[str] = []
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.is_symlink():
                            return Unreadable(f"{self.path(branch)}/{entry.name} is a link")
                        if entry.is_dir(follow_symlinks=False):
                            found.append(entry.name)
            except OSError as error:
                return Unreadable(f"{self.path(branch)} cannot be listed: {_said(error)}", transient=_transient(error))
            return tuple(sorted(found))

    def kill(self, branch: str) -> Absent | Unreadable | None:
        """Write ``1`` into ``C/branch/cgroup.kill``: the kernel kills every process in it and below. None once
        written, which is no evidence that anything has exited; only reading the branch empty is."""
        with self._directory(branch) as opened:
            if not isinstance(opened, tuple):
                return opened
            directory, root_mnt = opened
            where = f"{self.path(branch)}/cgroup.kill"
            try:
                fd = os.open("cgroup.kill", _WRITE, dir_fd=directory)
                try:
                    if not _on_mount(fd, directory, self.proc, root_mnt):
                        return Unreadable(f"{where} is not a cgroup file")
                    os.write(fd, b"1")
                finally:
                    os.close(fd)
            except OSError as error:
                return Unreadable(f"{where} cannot be written: {_said(error)}")
        return None

    def make(self, branch: str) -> None:
        """Create the cgroup ``C/branch``, private to this user; raise OSError when it cannot be made or exists."""
        parent, _, name = branch.rpartition("/")
        with self._directory(parent) as opened:
            if not isinstance(opened, tuple):
                raise OSError(f"{self.path(parent)} cannot be opened: {_text(opened)}")
            os.mkdir(name, 0o700, dir_fd=opened[0])

    def open_procs(self, branch: str) -> int:
        """A close-on-exec descriptor for writing ``C/branch/cgroup.procs``: what a worker places itself through."""
        with self._directory(branch) as opened:
            if not isinstance(opened, tuple):
                raise OSError(f"{self.path(branch)} cannot be opened: {_text(opened)}")
            directory, root_mnt = opened
            fd = os.open("cgroup.procs", _WRITE, dir_fd=directory)
            try:
                if not _on_mount(fd, directory, self.proc, root_mnt):
                    raise OSError(f"{self.path(branch)}/cgroup.procs is not a cgroup file")
            except BaseException:
                os.close(fd)
                raise
            return fd

    def remove(self, branch: str) -> None:
        """Remove the cgroup ``C/branch``; the kernel refuses one that still holds a process (OSError)."""
        parent, _, name = branch.rpartition("/")
        with self._directory(parent) as opened:
            if not isinstance(opened, tuple):
                raise OSError(f"{self.path(parent)} cannot be opened: {_text(opened)}")
            os.rmdir(name, dir_fd=opened[0])

    def cgroup_of(self, pid: int | None = None) -> str | Unreadable:
        """The cgroup the kernel has process ``pid`` (this process when None) in, from ``/proc/<pid>/cgroup``, which on
        a cgroup2-only host is the one line ``0::<path>``."""
        data = self._proc_record(pid, "cgroup")
        if isinstance(data, Unreadable):
            return data
        match = _CGROUP_LINE.fullmatch(data.decode("utf-8", "replace"))
        return match[1] if match else Unreadable(f"/proc/{pid or 'self'}/cgroup does not name one cgroup2 group")

    def no_new_privs(self, pid: int) -> bool | Unreadable:
        """Whether ``no_new_privs`` is set on process ``pid``, from ``NoNewPrivs`` in ``/proc/<pid>/status``."""
        data = self._proc_record(pid, "status")
        if isinstance(data, Unreadable):
            return data
        values = [line.split(b":", 1)[1].strip() for line in data.splitlines() if line.startswith(b"NoNewPrivs:")]
        if values not in ([b"0"], [b"1"]):
            return Unreadable(f"/proc/{pid}/status does not say whether no_new_privs is set")
        return values == [b"1"]

    def boot_id(self) -> str | Unreadable:
        """This boot's id, as the kernel gives it."""
        try:
            boot = (self.proc / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError) as error:
            return Unreadable(f"the kernel's boot id cannot be read: {_said(error)}")
        return boot if BOOT_ID.fullmatch(boot) else Unreadable("the kernel's boot id is not one")

    def _names(self, branch: str) -> list[str]:
        names = self.place.split("/") + (branch.split("/") if branch else [])
        if any(name in ("", ".", "..") for name in names):
            raise ValueError(f"not a branch of C: {branch!r}")
        return names

    @contextmanager
    def _directory(self, branch: str) -> Iterator[tuple[int, str | None] | Absent | Unreadable]:
        opened = self._open(branch)
        try:
            yield opened
        finally:
            if isinstance(opened, tuple):
                os.close(opened[0])

    def _open_root(self) -> tuple[int, int, str | None] | Unreadable:
        """Open ``self.root`` without following symlinks and verify its device and mount id against ``mountinfo``."""
        try:
            fd = os.open(self.root, _DIRECTORY)
        except OSError as error:
            return Unreadable(
                f"the cgroup2 mount at {self.root} cannot be checked: {_said(error)}", transient=_transient(error)
            )
        try:
            table = (self.proc / "self" / "mountinfo").read_text(encoding="utf-8")
            device = os.fstat(fd).st_dev
            mount: tuple[list[str], list[str]] | None = None
            for line in table.splitlines():
                fields, _, kinds = line.partition(" - ")
                parts = fields.split(" ")
                if len(parts) >= 5 and parts[4] == str(self.root):
                    mount = (parts, kinds.split(" "))
            if mount is None:
                return Unreadable(f"nothing is mounted at {self.root}")
            parts, kinds = mount
            if (
                not parts[0].isdigit()
                or kinds[0] != "cgroup2"
                or parts[3] != "/"
                or parts[2] != f"{os.major(device)}:{os.minor(device)}"
            ):
                return Unreadable(f"{self.root} is not the whole cgroup2 hierarchy ({kinds[0]} of {parts[3]})")
            mnt_id = _mnt_id(self.proc, fd)
            if mnt_id is not None and mnt_id != parts[0]:
                return Unreadable(f"{self.root} mount id {mnt_id} does not match mountinfo ({parts[0]})")
            opened, fd = fd, -1
            return opened, device, mnt_id
        except (OSError, UnicodeDecodeError) as error:
            return Unreadable(
                f"the cgroup2 mount at {self.root} cannot be checked: {_said(error)}",
                transient=isinstance(error, OSError) and _transient(error),
            )
        finally:
            if fd >= 0:
                os.close(fd)

    def _open(self, branch: str) -> tuple[int, str | None] | Absent | Unreadable:
        """Open ``C/branch`` from the verified root descriptor, never through a link or across any mount."""
        names = self._names(branch)
        root = self._open_root()
        if isinstance(root, Unreadable):
            return root
        fd: int | None
        fd, device, root_mnt = root
        where = str(self.root)
        try:
            for depth, name in enumerate(names, 1):
                where = f"{where}/{name}"
                try:
                    child = os.open(name, _DIRECTORY, dir_fd=fd)
                except FileNotFoundError:
                    return Absent(where) if depth == len(names) else Unreadable(f"{where} is missing")
                parent, fd = fd, child
                os.close(parent)
                if os.fstat(fd).st_dev != device:
                    return Unreadable(f"{where} is not on the cgroup2 mount")
                if root_mnt is not None and _mnt_id(self.proc, fd) != root_mnt:
                    return Unreadable(f"{where} crosses onto another mount")
            opened, fd = fd, None
            return opened, root_mnt
        except OSError as error:
            return Unreadable(f"{where} cannot be opened as a directory: {_said(error)}", transient=_transient(error))
        finally:
            if fd is not None:
                os.close(fd)

    def _read(self, branch: str, name: str) -> bytes | Absent | Unreadable:
        with self._directory(branch) as opened:
            if not isinstance(opened, tuple):
                return opened
            directory, root_mnt = opened
            where = f"{self.path(branch)}/{name}"
            try:
                fd = os.open(name, _READ, dir_fd=directory)
            except OSError as error:
                return Unreadable(f"{where} cannot be opened: {_said(error)}", transient=_transient(error))
            try:
                if not _on_mount(fd, directory, self.proc, root_mnt):
                    return Unreadable(f"{where} is not a cgroup file")
                return _whole(fd, where)
            except OSError as error:
                return Unreadable(f"{where} could not be read whole: {_said(error)}", transient=_transient(error))
            finally:
                os.close(fd)

    def _proc_record(self, pid: int | None, name: str) -> bytes | Unreadable:
        where = self.proc / ("self" if pid is None else str(pid)) / name
        try:
            fd = os.open(where, _READ)
        except OSError as error:
            return Unreadable(f"{where} cannot be opened: {_said(error)}", transient=_transient(error))
        try:
            return _whole(fd, str(where))
        except OSError as error:
            return Unreadable(f"{where} could not be read whole: {_said(error)}", transient=_transient(error))
        finally:
            os.close(fd)


def _whole(fd: int, where: str) -> bytes | Unreadable:
    chunks: list[bytes] = []
    size = 0
    while chunk := os.read(fd, _CHUNK):
        size += len(chunk)
        if size > MAX_RECORD:
            return Unreadable(f"{where} is larger than any record the kernel writes")
        chunks.append(chunk)
    return b"".join(chunks)


def _mnt_id(proc: Path, fd: int) -> str | None:
    """Kernel mount id of open descriptor ``fd`` from ``proc/self/fdinfo/<fd>``, or None when absent off Linux."""
    path = proc / "self" / "fdinfo" / str(fd)
    try:
        text = path.read_text(encoding="ascii")
    except FileNotFoundError:
        return "?" if sys.platform == "linux" and proc == PROC else None
    except UnicodeDecodeError:
        return "?"
    for line in text.splitlines():
        if line.startswith("mnt_id:"):
            value = line.partition(":")[2].strip()
            return value or "?"
    return "?"


def _on_mount(fd: int, directory: int, proc: Path, root_mnt: str | None) -> bool:
    """Whether ``fd`` is a regular file on the exact same device and verified mount as ``directory``."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_dev != os.fstat(directory).st_dev:
        return False
    if root_mnt is None:
        return True
    fd_mnt = _mnt_id(proc, fd)
    return fd_mnt is not None and fd_mnt != "?" and fd_mnt == root_mnt


def _lines(data: bytes) -> list[bytes] | None:
    """The lines of a kernel record, or None when its last line is cut short (no final newline)."""
    if not data:
        return []
    return data[:-1].split(b"\n") if data.endswith(b"\n") else None


def _transient(error: OSError) -> bool:
    return error.errno != errno.ENOENT and not lasting(error)


def _said(error: BaseException) -> str:
    return (error.strerror if isinstance(error, OSError) else None) or str(error)


def _text(answer: Absent | Unreadable) -> str:
    return "it is missing" if isinstance(answer, Absent) else answer.reason
