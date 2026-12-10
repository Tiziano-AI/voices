"""The Studio's private temporary folder, where an upload lives only for the request that sent it."""

import fcntl
import os
import shutil
import stat
import tempfile
import weakref
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from voices.domain.errors import PreviewStorageError


def default_spool_parent() -> Path:
    """Return this user's private parent for studio temporary folders."""
    return Path(tempfile.gettempdir()) / f"voices-studio-{os.getuid()}"


class StudioSpool:
    """One listener process's private temporary folder, locked for its lifetime.

    Each folder ``<parent>/<id>/`` has a sibling ``<id>.lock`` that its process holds with ``flock`` until it
    closes or dies. Opening a spool first removes every folder whose lock nobody holds, which reclaims what
    a crashed or killed studio left behind and never touches a live studio's uploads. Previews and reviews are
    jobs, kept in the job store, not here.
    """

    def __init__(self, parent: Path, instance_id: str, lock_fd: int) -> None:
        self._parent = parent
        self._instance_id = instance_id
        # A spool dropped without close() still releases its lock, leaving its folder for the next sweep.
        self._release_lock = weakref.finalize(self, os.close, lock_fd)

    @classmethod
    def open(cls, parent: Path | None = None) -> "StudioSpool":
        """Reclaim abandoned folders, then create and lock this process's own."""
        parent = _private_directory(parent or default_spool_parent())
        reclaim_abandoned_spools(parent)
        instance_id = uuid4().hex
        pending = parent / f".{instance_id}.pending"
        lock_fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Sweepers only consider ``*.lock``, so a lock becomes visible already held.
            pending.rename(parent / f"{instance_id}.lock")
            (parent / instance_id).mkdir(mode=0o700)
        except BaseException:
            os.close(lock_fd)
            pending.unlink(missing_ok=True)
            raise
        return cls(parent, instance_id, lock_fd)

    @property
    def root(self) -> Path:
        """Return this process's private temporary folder."""
        return self._parent / self._instance_id

    @contextmanager
    def attempt(self) -> Iterator[Path]:
        """Own one upload's files for its request, removed on success, failure or cancellation."""
        path = self.root / uuid4().hex
        path.mkdir(mode=0o700)
        try:
            yield path
        finally:
            shutil.rmtree(path)

    def close(self) -> None:
        """Remove this process's folder and release its lock."""
        if not self._release_lock.alive:
            return
        _remove_owned_tree(self._parent, self.root)
        (self._parent / f"{self._instance_id}.lock").unlink(missing_ok=True)
        self._release_lock()


def reclaim_abandoned_spools(parent: Path) -> list[str]:
    """Remove studio folders whose owning process is gone; return the reclaimed ids."""
    reclaimed: list[str] = []
    for lock_path in sorted(parent.glob("*.lock")):
        try:
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            _remove_owned_tree(parent, parent / lock_path.stem)
            lock_path.unlink(missing_ok=True)
            reclaimed.append(lock_path.stem)
        finally:
            os.close(lock_fd)
    return reclaimed


def _private_directory(path: Path) -> Path:
    """Create or accept only a real directory owned by this user with no group or other access."""
    with suppress(FileExistsError):
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PreviewStorageError(f"Studio temporary folder {path} must be a private directory owned by this user.")
    return path


def _remove_owned_tree(parent: Path, target: Path) -> None:
    """Remove one studio folder, only when it is a real directory directly inside the spool parent."""
    if not target.is_absolute() or target.parent != parent:
        raise PreviewStorageError(f"Refusing to remove {target}: it is not a studio temporary folder.")
    try:
        info = target.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(target)
    else:
        target.unlink()
