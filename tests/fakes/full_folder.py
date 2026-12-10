"""A disk that is full under one folder: the outputs or the library a publication writes into.

While :attr:`FullFolder.full` is set, every durable write under that folder that would take space (a file made or
filled, a folder made, a name linked) fails with ENOSPC, as on a full disk; reading, renaming and removing still work,
and the job store, elsewhere, still records. ``steps`` narrows which writes find it full, so a test can let a
publication commit and refuse only its last step.
"""

import errno
import fcntl
import os
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest

from voices.store import durable

FULL = "No space left on device"
STEPS = ("write_file", "fill_file", "make_directory", "link")


def folder_of(fd: int) -> Path:
    """The path of an open directory, as the kernel names it."""
    if hasattr(fcntl, "F_GETPATH"):  # macOS
        return Path(os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0")))
    return Path(os.readlink(f"/proc/self/fd/{fd}"))


class FullFolder:
    """Refuse the given durable writes under ``root`` while :attr:`full` is set; :attr:`refused` names each one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path, steps: Iterable[str] = STEPS) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve()
        self.full = threading.Event()
        self.full.set()
        self.refused: list[str] = []
        for step in steps:
            monkeypatch.setattr(durable, step, self._refusing(step, getattr(durable, step)))

    def free(self) -> None:
        self.full.clear()

    def _refusing(self, step: str, real: Callable[..., None]) -> Callable[..., None]:
        def write(dir_fd: int, *arguments: object, **options: object) -> None:
            folder = folder_of(dir_fd)
            if self.full.is_set() and (folder == self.root or self.root in folder.parents):
                self.refused.append(step)
                raise OSError(errno.ENOSPC, FULL)
            real(dir_fd, *arguments, **options)

        return write
