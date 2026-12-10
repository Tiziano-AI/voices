"""The DGX Spark worker's process group: signalled only while its leader is unreaped, and reaped only once empty.

The worker leads its own process group, and what it starts stays there unless it leaves. The leader's exit is
seen without reaping it (``waitid`` with ``WNOWAIT``): while it is an unreaped zombie its id, which is also the
group's, cannot be another process's or group's. Only in that window is whatever else of the group is alive
killed, and the leader is reaped once nothing else is alive, so "reaped" means the whole group has ended.
``docs/spark-worker.md`` owns this.
"""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Final

PROC: Final = Path("/proc")
_POLL: Final = 0.01  # While the leader runs: one cheap waitid each time.
_SWEEP: Final = 0.05  # Once it has exited: a member may take a while to die, and Linux reads all of /proc.

# The seams a test replaces. Nothing else in the service reaps or signals a worker.
_waitid = os.waitid
_waitpid = os.waitpid
_killpg = os.killpg


class GroupUnsettled(Exception):
    """The leader cannot be reaped as the end of its group: it was reaped elsewhere, or members still live."""


class WorkerGroup:
    """The process group a worker leads, from its start until this process has reaped the leader.

    Signals go to the group only while the leader is unreaped and was not reaped elsewhere, under the lock that
    reaping takes, so no signal can follow the reap or reach a reused id.
    """

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.pid: Final = process.pid
        self._process = process
        self._lock = threading.Lock()
        self._status: int | None = None
        self._exited = False  # The leader has exited and is still an unreaped zombie, or has been reaped.
        self._lost = False  # Something else in this process reaped it: its id may be reused, so it is left alone.

    @property
    def status(self) -> int | None:
        """The leader's exit status, or minus the signal that ended it, once reaped here; None until then."""
        return self._status

    @property
    def lost(self) -> bool:
        return self._lost

    def ended(self) -> bool:
        """Whether the leader is no longer running, seen without reaping it."""
        with self._lock:
            self._observe()
            return self._exited or self._lost

    def signal(self, number: signal.Signals) -> None:
        """Send ``number`` to the whole group, unless its leader has been reaped."""
        with self._lock:
            self._send(number)

    def reap(self, exit_by: float, empty_by: float) -> int | None:
        """Reap the leader once it has exited and nothing else in its group is alive, and return its status.

        Wait until ``exit_by`` (on ``time.monotonic``) for the leader to exit. Once it has, SIGKILL whatever else in
        the group is alive, again and again, until ``empty_by``. Return None when the leader still runs at
        ``exit_by``. Raise :class:`GroupUnsettled` when it was reaped elsewhere, or members still live at
        ``empty_by``: the leader then stays unreaped, so a later call can still reach its group.
        """
        while True:
            with self._lock:
                if self._status is None and not self._lost and self._observe():
                    if members_alive(self.pid):
                        self._send(signal.SIGKILL)
                    else:
                        self._reap()
                status, exited, lost = self._status, self._exited, self._lost
            if status is not None:
                return status
            now = time.monotonic()
            if lost or (exited and now >= empty_by):
                raise GroupUnsettled
            if not exited and now >= exit_by:
                return None
            time.sleep(_SWEEP if exited else _POLL)

    def _observe(self) -> bool:
        """Whether the leader has exited; it stays a zombie, so its id and its group's stay taken. Hold the lock."""
        if not (self._exited or self._lost):
            try:
                self._exited = _waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
            except ChildProcessError:
                self._lost = True
        return self._exited

    def _send(self, number: signal.Signals) -> None:
        if self._status is None and not self._lost:
            try:
                _killpg(self.pid, number)
            except ProcessLookupError, PermissionError:
                pass  # Nothing in the group can take it; macOS answers EPERM when only zombies are left.

    def _reap(self) -> None:
        try:
            pid, raw = _waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self._lost = True
            return
        if pid == self.pid:
            self._status = os.waitstatus_to_exitcode(raw)
            self._process.returncode = self._status


def members_alive(group: int, *, platform: str = sys.platform, proc: Path = PROC) -> bool:
    """Whether a process of ``group`` other than its leader, which has exited, is alive or cannot be ruled out.

    Call it only while the leader is an unreaped zombie, so the group cannot be anyone else's. A member that has
    exited but that its new parent has not yet collected holds no memory and is not alive. On Linux this reads
    ``/proc``, because ``kill(-group, 0)`` succeeds there while the zombie leader is in the group; on macOS
    ``kill(-group, 0)`` skips zombies and fails once nothing else this user could signal is left.
    """
    if platform == "linux":
        try:
            return _linux_members_alive(proc, group)
        except OSError, ValueError, IndexError:
            return True  # /proc cannot be read as Linux writes it, so nothing rules a member out.
    if platform != "darwin":
        return True
    try:
        os.killpg(group, 0)  # Sends nothing.
    except ProcessLookupError, PermissionError:
        return False
    return True


def _linux_members_alive(proc: Path, group: int) -> bool:
    """Whether ``proc`` lists a process in ``group``, other than the leader, that has not exited.

    ``/proc/<pid>/stat`` gives, after the command name in parentheses, the state (field 3), the process group
    (field 5) and the thread count (field 20). A process has exited when its state is Z or X and at most one
    thread, the zombie main thread, is left; a zombie main thread beside running threads is a live process.
    """
    with os.scandir(proc) as entries:
        for entry in entries:
            if not entry.name.isdigit() or int(entry.name) == group:
                continue
            try:
                line = (proc / entry.name / "stat").read_bytes()
            except OSError:
                continue  # Gone since the listing, or another user's that this one may not read.
            fields = line[line.rindex(b")") + 2 :].split()
            state, pgrp, threads = fields[0], int(fields[2]), int(fields[17])
            if pgrp == group and not (state in (b"Z", b"X") and threads <= 1):
                return True
    return False
