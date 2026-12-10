"""Where a Mac Studio keeps its jobs, so a restart remembers what was queued, played and published.

Each library and outputs folder pair has one job store, ``~/.local/state/voices/studio/<pair>/jobs``, where
``<pair>`` digests the two resolved paths. A Studio holds the pair's ``studio.lock`` with ``flock`` for as long as it
runs, so a second Studio on the same pair is refused instead of running the same jobs twice; the lock goes with the
process, however it ends.
"""

import fcntl
import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from voices.domain.errors import InvalidInputError, StudioInUseError
from voices.store import durable

DEFAULT_STUDIO_STATE = Path("~/.local/state/voices/studio")


def studio_state_folder(library: Path, out_dir: Path, state_root: Path = DEFAULT_STUDIO_STATE) -> Path:
    """Name the folder that keeps one library and outputs pair's Studio state."""
    pair = f"{library.expanduser().resolve(strict=False)}\0{out_dir.expanduser().resolve(strict=False)}"
    return state_root.expanduser() / hashlib.sha256(pair.encode("utf-8")).hexdigest()[:16]


@contextmanager
def hold_studio_jobs(library: Path, out_dir: Path, state_root: Path = DEFAULT_STUDIO_STATE) -> Iterator[Path]:
    """Hold one pair's job store for this process and yield its root; refuse when another Studio holds it."""
    folder = studio_state_folder(library, out_dir, state_root)
    durable.make_directories(folder, 0o700)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise InvalidInputError(f"Studio state folder {folder} must be a private directory owned by this user.")
    lock_fd = os.open(folder / "studio.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StudioInUseError(
                f"Another Voices Studio already serves the library {library} with outputs in {out_dir}. "
                "Use that Studio, or stop it before starting another."
            ) from None
        yield folder / "jobs"
    finally:
        os.close(lock_fd)
