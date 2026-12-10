"""The filesystem effects a publication makes, one function per effect.

Publication code changes the disk only through the functions here. Each one acts relative to an open directory
descriptor, so a path component cannot be swapped for a symlink in between, and each is one effect, so a test can
stop the process at any of them and check what recovery makes of the result.
"""

import fcntl
import os
import stat
import sys
from pathlib import Path

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
LOCK_FLAGS = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
LOCK_OPEN_ATTEMPTS = 3


def open_directory(name: str | Path, *, dir_fd: int | None = None) -> int:
    """Open a real directory, never through a symlink at its last component."""
    return os.open(name, DIRECTORY_FLAGS, dir_fd=dir_fd)


def open_lock(dir_fd: int, name: str) -> int:
    """Open a lock file, creating it when missing, never through a symlink; a lock file holds no state.

    macOS can fail a create that races another create of the same new name with ENOENT although its directory
    exists; the name exists by then, so it is opened again.
    """
    for _attempt in range(LOCK_OPEN_ATTEMPTS - 1):
        try:
            return os.open(name, LOCK_FLAGS, 0o600, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
    return os.open(name, LOCK_FLAGS, 0o600, dir_fd=dir_fd)


def entry(dir_fd: int, name: str) -> os.stat_result | None:
    """Describe one directory entry itself (a symlink is not followed), or None when the name is free."""
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def is_directory(info: os.stat_result | None) -> bool:
    """Return whether an entry is a real directory, not a symlink to one."""
    return info is not None and stat.S_ISDIR(info.st_mode)


def is_regular_file(info: os.stat_result | None) -> bool:
    """Return whether an entry is a regular file, not a symlink to one."""
    return info is not None and stat.S_ISREG(info.st_mode)


def make_directory(dir_fd: int, name: str, mode: int) -> None:
    """Create one directory; an existing name fails."""
    os.mkdir(name, mode, dir_fd=dir_fd)


def write_file(dir_fd: int, name: str, data: bytes, mode: int = 0o666) -> None:
    """Create one new file holding exactly these bytes; an existing name fails, so nothing is overwritten.

    ``mode`` is the new file's permission before the umask; a private file passes ``0o600``.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(name, flags, mode, dir_fd=dir_fd)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def fill_file(dir_fd: int, name: str, data: bytes, *, device: int, inode: int) -> None:
    """Write these bytes into the empty file ``name`` already holds, only while it is that file (``device`` and
    ``inode``) and still empty; anything else at the name is refused untouched with ``FileExistsError``."""
    fd = os.open(name, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (device, inode) or not stat.S_ISREG(info.st_mode) or info.st_size:
            raise FileExistsError(f"{name} is no longer the empty file this step made")
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def sync_file(dir_fd: int, name: str) -> None:
    """Make one file's contents durable."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        _sync(fd)
    finally:
        os.close(fd)


def sync_directory(dir_fd: int) -> None:
    """Make a directory's entries (names created, linked, renamed or removed in it) durable."""
    _sync(dir_fd)


def link(dir_fd: int, source: str, target: str) -> None:
    """Give a file a second name in the same directory; an existing target fails, so nothing is overwritten."""
    os.link(source, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)


def rename(dir_fd: int, source: str, target: str) -> None:
    """Move one name within a directory in one atomic step."""
    os.rename(source, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def unlink(dir_fd: int, name: str) -> None:
    """Remove one non-directory name."""
    os.unlink(name, dir_fd=dir_fd)


def remove_directory(dir_fd: int, name: str) -> None:
    """Remove one empty directory; a directory that holds anything is refused untouched."""
    os.rmdir(name, dir_fd=dir_fd)


def remove_tree(dir_fd: int, name: str) -> None:
    """Remove a directory and everything under it, one name at a time, never following a symlink."""
    fd = open_directory(name, dir_fd=dir_fd)
    try:
        for child in sorted(os.listdir(fd)):
            if is_directory(entry(fd, child)):
                remove_tree(fd, child)
            else:
                unlink(fd, child)
    finally:
        os.close(fd)
    remove_directory(dir_fd, name)


def make_directories(path: Path, mode: int = 0o777) -> None:
    """Create a directory and any missing parents, making each new name durable in its parent."""
    missing: list[Path] = []
    candidate = path
    while not candidate.exists() and not candidate.is_symlink() and candidate.parent != candidate:
        missing.append(candidate)
        candidate = candidate.parent
    for directory in reversed(missing):
        parent_fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            make_directory(parent_fd, directory.name, mode)
            sync_directory(parent_fd)
        except FileExistsError:
            if not is_directory(entry(parent_fd, directory.name)):
                raise  # Another writer made the same directory at the same moment; anything else is refused.
        finally:
            os.close(parent_fd)


def _sync(fd: int) -> None:
    """Flush to stable storage: on macOS plain fsync stops at the drive's cache, so ask for a full flush."""
    if sys.platform == "darwin":
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:
            pass  # A file system without full flush support still gets the strongest flush it offers.
    os.fsync(fd)
