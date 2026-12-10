"""Stop the process at one filesystem effect of a publication, and record every effect it makes.

Every change a publication makes to the disk goes through ``voices.store.durable``. ``CrashingDisk`` wraps each of
those functions: it records the call, and at the chosen effect it raises :class:`Crash` instead of acting. After
that no effect happens at all, so the disk is exactly what a process killed at that point leaves behind; cleanup
code that a real crash would never run cannot tidy it up.

Flushes are recorded but not performed: a process crash keeps whatever the kernel already accepted, so a flush
changes nothing these tests can observe. Their order is checked from the recorded trace instead.
"""

import fcntl
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from voices.store import durable

EFFECTS = (
    "make_directory",
    "write_file",
    "fill_file",
    "sync_file",
    "sync_directory",
    "link",
    "rename",
    "unlink",
    "remove_directory",
)


class Crash(BaseException):
    """The process died here; ``BaseException`` so no ``except Exception`` handler can clean up after it."""


def directory_name(fd: int) -> str:
    """Name the directory an open descriptor refers to, for readable traces."""
    if sys.platform == "darwin":
        path = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()
    else:
        path = os.readlink(f"/proc/self/fd/{fd}")
    return Path(path).name


def _describe(name: str, args: tuple[object, ...]) -> tuple[str, ...]:
    """Render one effect as names only: the directory, the entries, and the state a journal write records."""
    fd = args[0]
    assert isinstance(fd, int)
    where = directory_name(fd)
    names = tuple(str(arg) for arg in args[1:] if isinstance(arg, str))
    if name == "write_file" and str(args[1]).endswith(".tmp"):
        data = args[2]
        assert isinstance(data, bytes)
        return (name, where, *names, json.loads(data)["state"])
    return (name, where, *names)


class CrashingDisk:
    """Record each durable effect; raise :class:`Crash` at effect number ``crash_at`` (1-based) and after it.

    With ``fail_once`` the effect at ``crash_at`` fails with an ``OSError`` instead, as a full disk or an I/O
    error would, and the process lives on: later effects happen, so the publication's own handling runs.
    """

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, crash_at: int | None = None, *, fail_once: bool = False
    ) -> None:
        self.trace: list[tuple[str, ...]] = []
        self.crash_at = crash_at
        self.fail_once = fail_once
        self.crashed = False
        for name in EFFECTS:
            monkeypatch.setattr(durable, name, self._wrap(name, getattr(durable, name)))

    def _wrap(self, name: str, effect: Callable[..., None]) -> Callable[..., None]:
        def act(*args: object, **options: object) -> None:
            if self.crashed:
                raise Crash(f"no effect after the crash: {name}")
            self.trace.append(_describe(name, args))
            if len(self.trace) == self.crash_at:
                if self.fail_once:
                    raise OSError(f"injected failure at effect {len(self.trace)}: {self.trace[-1]}")
                self.crashed = True
                raise Crash(f"crashed before effect {len(self.trace)}: {self.trace[-1]}")
            if name not in ("sync_file", "sync_directory"):
                effect(*args, **options)

        return act


def disk_state(root: Path) -> dict[str, bytes]:
    """Every file under ``root`` with its bytes, and every hidden directory; locks and plain directories aside.

    Two states compare equal exactly when every reader sees the same thing and no staged or retired leftover exists:
    an empty visible directory (such as a new voice's output folder) changes nothing a reader sees.
    """
    state: dict[str, bytes] = {}
    if not root.exists():
        return state
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            state[relative] = b"symlink:" + str(path.readlink()).encode()
        elif path.is_dir():
            if path.name.startswith(".") and path.name != ".publications":
                state[relative + "/"] = b"hidden directory"
        elif path.name not in (".lock", ".render.lock"):
            state[relative] = path.read_bytes()
    return state
