"""The DGX Spark worker's private root and its whole environment: what the worker may write stays in the root.

``calls/`` and ``refs/`` hold its attempts and references (``docs/spark-worker.md``); its environment points the
engine's home, caches and temporary files at ``home/``, ``cache/`` and ``tmp/`` beside them.
"""

import os
import stat
from pathlib import Path
from typing import Final

from voices.domain.errors import SparkStateError
from voices.spark_worker import protocol
from voices.store import durable

HOME, CACHE, TMP = "home", "cache", "tmp"
FOLDERS: Final = (HOME, CACHE, TMP, protocol.CALLS, protocol.REFS)


def worker_environment(root: Path) -> dict[str, str]:
    """The worker's whole environment: nothing from the service's, so no token, path or preload reaches it.

    Home, caches and temporary files stay in the worker's root; the Hugging Face libraries stay offline, since
    checkpoints are read by path and the worker downloads nothing; the locale is fixed to UTF-8. Numba, which
    librosa uses, would otherwise write its compiled cache beside librosa inside the engine environment.
    """
    return {
        "HOME": str(root / HOME),
        "XDG_CACHE_HOME": str(root / CACHE),
        "NUMBA_CACHE_DIR": str(root / CACHE / "numba"),
        "TMPDIR": str(root / TMP),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "LC_ALL": "C.UTF-8",
    }


def prepare_root(root: Path) -> None:
    """Make ``root`` and its folders this user's private directories (mode 0700), creating the missing ones.

    Raise :class:`SparkStateError` for a link, a non-directory, another user's folder or another mode; nothing that
    exists is repaired.
    """
    try:
        parent = durable.open_directory(root.parent)
        try:
            fd = _private(parent, root.name, root)
        finally:
            os.close(parent)
        try:
            for name in FOLDERS:
                os.close(_private(fd, name, root / name))
        finally:
            os.close(fd)
    except OSError as error:
        raise SparkStateError(f"Cannot prepare the worker folder {root}: {error.strerror or error}.") from error


def _private(parent_fd: int, name: str, path: Path) -> int:
    """Open folder ``name`` without following a link, made mode 0700 when missing; refuse it unless private."""
    made = False
    if durable.entry(parent_fd, name) is None:
        try:
            durable.make_directory(parent_fd, name, 0o700)
            made = True
        except FileExistsError:
            pass  # Made meanwhile by another process; checked like any existing folder.
    fd = durable.open_directory(name, dir_fd=parent_fd)
    try:
        if made:
            os.fchmod(fd, 0o700)  # The umask may have taken bits from mkdir's mode.
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            mode = stat.S_IMODE(info.st_mode)
            raise SparkStateError(f"{path} must be this user's private directory (mode 0700), not mode {mode:04o}.")
    except BaseException:
        os.close(fd)
        raise
    return fd
