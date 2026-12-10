"""One grant's worker on the DGX Spark, from the permission to start it to its leader's observed exit, and the live
proof that lets the running service release that grant.

A grant has one launch, in one of four states: ``none``; ``launching``, permission taken under custody before
``Popen`` is called; :class:`Leader`, ``Popen`` returned; :class:`Exited`, the leader's exit seen by ``waitid`` with
``WNOWAIT`` and saved before anyone reaps it. A grant with no worker (reserve succeeded, then memory or a handover said
no) is the ``none`` case. The worker is a plain direct child, ``python -I -B -S <script> ... <fd> <cgroup>``, leading
its own process group, handed one descriptor open on ``C/worker-<G>/cgroup.procs``. It places itself through it and
sets ``no_new_privs`` (:mod:`voices.spark_worker.confine`); the parent believes neither until the kernel's records
say so. The custodian is the only reaper: an unreaped leader's id is pinned, so it alone is signalled directly, which
also ends a leader that has not yet placed itself. A leader gone with no saved exit is lost evidence, never success.

What cannot be classified for certain ends the service on purpose (``os._exit(70)`` through the ``exit`` seam), never
an exception: ``Popen`` raising or not returning within its limit, a leader not placing itself within its limit, a
leader reaped elsewhere. No deadline ever authorises a release; only :meth:`Launch.proved` does.
"""

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, NoReturn

from voices.spark.custody.seam import Absent, Exit, Kernel, Unreadable, die, worker_branch

POPEN_WITHIN: Final = 10.0
PLACE_WITHIN: Final = 10.0
KILL_EVERY: Final = 0.25  # How often the custodian ends a draining worker again until the proof holds.
_LOOK: Final = 0.01

# The seams a test replaces; nothing else in the service waits for or signals a worker.
_waitid = os.waitid
_waitpid = os.waitpid
_kill = os.kill

Popen = Callable[..., subprocess.Popen[bytes]]


@dataclass(frozen=True, slots=True)
class Leader:
    """``Popen`` returned this leader; its exit has not been seen."""

    pid: int


@dataclass(frozen=True, slots=True)
class Exited:
    """The leader's exit, seen without reaping it: its exit status, or minus the signal that ended it."""

    pid: int
    status: int
    reaped: bool = False


LaunchState = Literal["none", "launching"] | Leader | Exited


@dataclass(frozen=True, slots=True)
class Proved:
    """The live proof holds: the grant may be released now, under the slot mutex the caller holds."""


@dataclass(frozen=True, slots=True)
class NotProved:
    """The live proof does not hold, and why: the grant stays held, and the service says so."""

    reason: str


class LaunchNotStarted(Exception):
    """The launch was proved not started: ``Popen`` was never called. The grant takes no other launch."""


class SlotMutex:
    """The one mutex under which everything that changes the slot or its record runs, one at a time: writing the
    record, reserve, bind, release, removing the record. It knows which thread holds it, for the live proof."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holder: int | None = None

    def __enter__(self) -> "SlotMutex":
        self._lock.acquire()
        self._holder = threading.get_ident()
        return self

    def __exit__(self, *_: object) -> None:
        self._holder = None
        self._lock.release()

    def held(self) -> bool:
        """Whether the calling thread holds it."""
        return self._holder == threading.get_ident()


class Launch:
    """The one launch grant ``grant`` may have. Its lock guards facts only, never I/O or a wait."""

    def __init__(self, grant: str, kernel: Kernel, *, exit: Exit = die, popen: Popen = subprocess.Popen) -> None:
        self.grant = grant
        self.branch = worker_branch(grant)
        self._kernel = kernel
        self._exit = exit
        self._popen = popen
        self._lock = threading.Lock()
        self._state: LaunchState = "none"
        self._drained = False
        self._process: subprocess.Popen[bytes] | None = None  # Held so nothing but reap() ever collects it.

    @property
    def state(self) -> LaunchState:
        with self._lock:
            return self._state

    @property
    def drained(self) -> bool:
        with self._lock:
            return self._drained

    def drain(self) -> None:
        """Latch the drain for this grant: no launch is admitted from now on."""
        with self._lock:
            self._drained = True

    def admit(self) -> bool:
        """Take the permission to launch, ``none`` to ``launching``; False once drained or after the one launch."""
        with self._lock:
            if self._drained or self._state != "none":
                return False
            self._state = "launching"
            return True

    def start(
        self,
        python: Path,
        script: Path,
        *arguments: str,
        cwd: Path,
        env: Mapping[str, str],
        stdin: int,
        stdout: int,
        stderr: int | None = None,
        pass_fds: Sequence[int] = (),
        within: float = POPEN_WITHIN,
    ) -> int:
        """Start the admitted launch and return its leader's id.

        Makes ``C/worker-<G>``, opens its ``cgroup.procs`` and runs ``python -I -B -S script *arguments <fd> <C/worker-
        <G>>`` as a direct child leading its own group, with exactly ``env`` and, beyond its three streams, only
        ``pass_fds`` and that descriptor. ``stdin`` and ``stdout`` are the child's pipe ends, closed here whatever
        happens. Raise :class:`LaunchNotStarted` when the launch was drained or its cgroup could not be prepared; die
        when ``Popen`` raises or has not returned within ``within`` seconds.
        """
        try:
            with self._lock:
                if self._state != "launching":
                    raise RuntimeError("start() runs only the launch admit() permitted.")
                drained = self._drained
            if drained:
                self.not_started("its grant was drained before it started")
            procs = self._prepare()
            argv = [str(python), "-I", "-B", "-S", str(script), *arguments, str(procs), self._kernel.path(self.branch)]
            try:
                process = self._spawn(
                    argv, within, cwd=cwd, env=dict(env), stdin=stdin, stdout=stdout, stderr=stderr,
                    pass_fds=(*pass_fds, procs),
                )  # fmt: skip
            finally:
                os.close(procs)
        finally:
            for fd in (stdin, stdout):
                os.close(fd)
        with self._lock:
            self._process = process
            self._state = Leader(process.pid)
        return process.pid

    def placed(self, within: float = PLACE_WITHIN) -> bool:
        """True once the kernel's records show the leader in ``C/worker-<G>`` with ``no_new_privs`` set; the leader's
        own word is never asked. False when it exits first (its exit is then saved). Neither within ``within``
        seconds: the service dies, since a leader that never placed itself is reached only from its old branch."""
        with self._lock:
            state = self._state
        if not isinstance(state, Leader):
            if isinstance(state, Exited):
                return False
            raise RuntimeError("Only a started leader is checked for its place.")
        where = self._kernel.path(self.branch)
        deadline = time.monotonic() + within
        while not self.observe():
            if self._kernel.cgroup_of(state.pid) == where and self._kernel.no_new_privs(state.pid) is True:
                return True
            if time.monotonic() >= deadline:
                self._exit(f"the speech engine (process {state.pid}) was not in {where} within {within:g} s")
            time.sleep(_LOOK)
        return False

    def observe(self) -> bool:
        """Whether the leader has exited, seen with ``waitid(WNOWAIT)`` and saved; it stays an unreaped zombie, so its
        id stays pinned. A leader gone with no saved exit (reaped elsewhere) breaks custody: the service dies."""
        with self._lock:
            state = self._state
        if isinstance(state, Exited):
            return True
        if not isinstance(state, Leader):
            return False
        try:
            seen = _waitid(os.P_PID, state.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            with self._lock:
                if isinstance(self._state, Exited):
                    return True
            self._exit(f"the speech engine (process {state.pid}) was collected by something other than its custodian")
        if seen is None:
            return False
        status = seen.si_status if seen.si_code == os.CLD_EXITED else -seen.si_status
        with self._lock:
            if self._state == state:
                self._state = Exited(state.pid, status)
        return True

    def end(self) -> Absent | Unreadable | None:
        """One pass at ending the worker: SIGKILL straight to the leader while it runs unreaped (this covers one that
        has not placed itself), then ``cgroup.kill`` on ``C/worker-<G>``, whose answer is returned. Neither is evidence
        that anything has exited; the custodian repeats this every ``KILL_EVERY`` seconds until :meth:`proved`."""
        if not self.observe():
            with self._lock:  # reap() takes this lock and needs an exit, so the id cannot be freed meanwhile.
                state = self._state
                if isinstance(state, Leader):
                    try:
                        _kill(state.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass  # Exited between the look and the signal: a zombie, still pinned.
        return self._kernel.kill(self.branch)

    def proved(self, mutex: SlotMutex) -> Proved | NotProved:
        """The live proof for this grant, in its order: (1) admission is closed, the drain latched; (2) the launch is
        settled, ``none`` with the drain latched or the leader's exit saved; (3) then ``C/worker-<G>`` reads
        ``populated 0`` or is absent; (4) the caller holds the slot mutex, so no slot-changing command is in flight.
        Release is launched only on :class:`Proved`."""
        with self._lock:
            drained, state = self._drained, self._state
        if not drained:
            return NotProved("admission for this grant is still open")
        if state == "launching":
            return NotProved("its speech engine is being started")
        if isinstance(state, Leader):
            return NotProved(f"its speech engine (process {state.pid}) has not been seen to exit")
        populated = self._kernel.populated(self.branch)
        if isinstance(populated, Unreadable):
            return NotProved(populated.reason)
        if populated is True:
            return NotProved(f"{self._kernel.path(self.branch)} still holds processes")
        if not mutex.held():
            return NotProved("the slot mutex is not held, so a slot command may be in flight")
        return Proved()

    def reap(self) -> int:
        """Collect the exited leader and return its saved status. The custodian alone calls this, after
        :meth:`observe` saved the exit; the leader's id is free from then on."""
        with self._lock:
            state = self._state
            if not isinstance(state, Exited) or state.reaped:
                raise RuntimeError("Only an exit that was seen and not yet collected is reaped.")
            try:
                _waitpid(state.pid, 0)
            except ChildProcessError:
                lost = True
            else:
                lost = False
                self._state = Exited(state.pid, state.status, reaped=True)
                if self._process is not None:
                    self._process.returncode = state.status  # Popen must never wait for it again.
        if lost:
            self._exit(f"the speech engine (process {state.pid}) was collected by something other than its custodian")
        return state.status

    def retire(self) -> None:
        """Remove the grant's empty cgroup once its release is acknowledged. A branch that cannot be removed stays,
        empty, and every census reads it as such."""
        try:
            self._kernel.remove(self.branch)
        except OSError:
            pass

    def _prepare(self) -> int:
        """Make ``C/worker-<G>`` and open its ``cgroup.procs``; either failing proves the launch not started."""
        try:
            self._kernel.make(self.branch)
        except OSError as error:
            self.not_started(f"its cgroup could not be made ({error.strerror or error})")
        try:
            return self._kernel.open_procs(self.branch)
        except OSError as error:
            self.retire()
            self.not_started(f"its cgroup could not be opened ({error.strerror or error})")

    def _spawn(self, argv: list[str], within: float, **options: object) -> subprocess.Popen[bytes]:
        """``Popen`` under a timer that ends the service when it has not returned within ``within`` seconds."""
        stuck = f"starting the speech engine did not return within {within:g} s"
        timer = threading.Timer(within, self._exit, (stuck,))
        timer.daemon = True
        try:
            timer.start()
        except BaseException as error:
            self.not_started(f"its start watchdog could not be started ({error})")
        try:
            return self._popen(argv, close_fds=True, process_group=0, umask=0o077, **options)
        except BaseException as error:
            self._exit(f"starting the speech engine failed after its launch was admitted ({error!r})")
        finally:
            timer.cancel()

    def not_started(self, why: str) -> NoReturn:
        """Record that an admitted launch failed before ``Popen`` ran, closing admission and freeing the state."""
        with self._lock:
            if self._state != "launching":
                raise RuntimeError("not_started() marks only a launch that admit() permitted and never spawned.")
            self._state = "none"
            self._drained = True
        raise LaunchNotStarted(f"The speech engine was not started: {why}.")
