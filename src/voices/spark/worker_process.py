"""The DGX Spark service's one GPU worker: started behind its barrier, asked one request at a time, and ended.

:func:`spawn` execs ``<python> -I -B <main.py> <engines.py>`` directly, as a child leading its own process group,
in the worker's private root, with only :func:`~voices.spark.worker_root.worker_environment` and, beyond the
standard three, only the service lock's descriptor; it returns at the barrier after a valid ``hello``.
:meth:`WorkerProcess.open` alone opens the barrier. Any other ending of a worker reaches the lane as
:class:`~voices.domain.errors.WorkerGoneError` (reaped) or :class:`~voices.domain.errors.WorkerExitAmbiguousError`,
never as a reply. Signals go only to the group of the child this object started, while it is unreaped, under the
lock its reaping takes, so neither its id nor its group can have been reused. ``docs/spark-worker.md`` owns this.
"""

import os
import selectors
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final, NoReturn

from voices.domain.errors import WorkerEnding, WorkerExitAmbiguousError, WorkerGoneError
from voices.spark.worker_root import prepare_root, worker_environment
from voices.spark_worker import protocol
from voices.spark_worker.protocol import Frame

WORKER_DIR: Final = Path(protocol.__file__).parent
MAIN: Final = WORKER_DIR / "main.py"
ENGINES: Final = WORKER_DIR / "engines.py"
HELLO_WITHIN: Final = 10.0
OPEN_WITHIN: Final = 120.0  # Opening imports Torch and starts CUDA.
TERM_GRACE: Final = 2.0
KILL_WAIT: Final = 3.0
_POLL: Final = 0.01
_CHUNK: Final = 64 * 1024

# The seams a test replaces. Nothing else in this module reaps or signals a process.
_waitpid = os.waitpid
_killpg = os.killpg

_EXITS: Final = {
    0: "The speech engine ended.",
    1: "The speech engine failed and stopped.",
    2: "The speech engine refused to start, because Voices started it the wrong way.",
    protocol.EXIT_BAD_FRAME: "The speech engine could not read what Voices sent it and stopped.",
    protocol.EXIT_ENGINE_UNAVAILABLE: "The speech engine could not be opened on this machine.",
    protocol.EXIT_CUDA_FATAL: "The speech engine hit a GPU error and stopped.",
    protocol.EXIT_ENGINE_FAILED: "The speech engine failed during a call and stopped.",
    protocol.EXIT_STREAM_LOST: "The speech engine lost its connection to Voices and stopped.",
}
_FATAL_EXITS: Final = {**protocol.FATAL_EVENTS, **protocol.FATAL_REPLIES}


def spawn(
    python: Path,
    main: Path,
    engines: Path,
    root: Path,
    lock_fd: int,
    *,
    stderr: int | None = None,
    hello_within: float = HELLO_WITHIN,
    grace: float = TERM_GRACE,
) -> "WorkerProcess":
    """Start a worker behind its barrier and return it once its ``hello`` is valid; the barrier stays closed.

    ``root`` is prepared by :func:`~voices.spark.worker_root.prepare_root`; stderr goes to ``stderr`` (the
    service's own when None). Raise :class:`WorkerGoneError` when the worker cannot start or ends before a valid
    ``hello`` within ``hello_within`` seconds, and :class:`WorkerExitAmbiguousError` when it then cannot be reaped.
    """
    for path in (python, main, engines, root):
        if not path.is_absolute():
            raise ValueError(f"The worker is started by absolute paths only, not {path}.")
    if os.get_inheritable(lock_fd) or not stat.S_ISREG(os.fstat(lock_fd).st_mode):
        raise ValueError("The service lock must be an open lock file whose descriptor is close-on-exec.")
    prepare_root(root)
    try:
        process = subprocess.Popen(
            [str(python), "-I", "-B", str(main), str(engines)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            cwd=root,
            env=worker_environment(root),
            close_fds=True,
            pass_fds=(lock_fd,),
            process_group=0,
            umask=0o077,
        )
    except OSError as error:
        message = f"The speech engine could not be started: {error.strerror or error}."
        raise WorkerGoneError(message, ending="not_started", status=None) from error
    worker = WorkerProcess(process, grace)
    worker._greet(hello_within)
    return worker


class _Broken(Exception):
    """The worker said something the protocol does not allow; the text completes "The speech engine ..."."""


class _Closed(Exception):
    """The worker's end of a pipe is closed."""


class _Overdue(Exception):
    """The deadline passed before the worker answered or took the request."""


class WorkerProcess:
    """One worker this process started and owns until it has reaped it. Only :func:`spawn` makes one.

    ``status`` stays None until this process has reaped the worker; then it is the exit status, or minus the
    signal that ended it. Frames are exchanged one request at a time; ``stop`` may come from any thread.
    """

    def __init__(self, process: subprocess.Popen[bytes], grace: float) -> None:
        if process.stdin is None or process.stdout is None:
            raise ValueError("A worker needs both of its pipes.")
        self.pid: Final = process.pid
        self.hello: Frame = {}
        self.ready: Frame | None = None
        self._process = process
        self._input, self._output = process.stdin, process.stdout
        self._grace = grace
        self._readable = selectors.DefaultSelector()
        self._readable.register(self._output.fileno(), selectors.EVENT_READ)
        self._writable = selectors.DefaultSelector()
        self._writable.register(self._input.fileno(), selectors.EVENT_WRITE)
        os.set_blocking(self._input.fileno(), False)
        self._buffer = b""
        self._state = threading.Lock()  # Signalling and reaping, so that no signal can follow the reap.
        self._turn = threading.Lock()  # One exchange of frames at a time, and the pipes it uses.
        self._ending_lock = threading.Lock()  # One ending under way at a time; an exchange waits for it.
        self._status: int | None = None
        self._lost = False
        self._ending: tuple[WorkerEnding, str | None, str | None, str | None] | None = None
        self._opened = False
        self._last_id = 0

    @property
    def status(self) -> int | None:
        return self._status

    def open(self, grant: str, timeout: float = OPEN_WITHIN) -> Frame:
        """Open the barrier for ``grant`` and return the worker's ``ready``; call it only after a validated bind.

        A ``fatal`` answer (the engines module cannot be opened) ends the worker, as :class:`WorkerGoneError`.
        """
        line = protocol.encode(protocol.check_request({"op": "open", "grant": grant}))
        with self._exchanging():
            if self._opened:
                raise RuntimeError("The worker's barrier opens once.")
            self._opened = True
            self.ready = self._exchange(line, timeout, lambda frame: protocol.check_open_answer(frame, grant))
            return self.ready

    def request(self, frame: Frame, timeout: float) -> Frame:
        """Send one request (any but ``open``, without ``id``: ids are given here, rising) and return its reply.

        The reply is a result, or a refusal after which the worker keeps serving. A fatal reply, an exit, a bad or
        misaddressed reply, output nobody asked for or no reply within ``timeout`` seconds ends the worker and
        raises. A malformed request raises ``ValueError`` before anything is sent.
        """
        if "id" in frame or frame.get("op") == "open":
            raise ValueError("A request carries no id, and only open() opens the barrier.")
        with self._exchanging():
            if not self._opened:
                raise RuntimeError("The worker takes requests only after open().")
            request = protocol.check_request({**frame, "id": self._last_id + 1})
            line = protocol.encode(request)
            self._last_id = request["id"]
            return self._exchange(line, timeout, lambda reply: _reply(request, reply))

    def stop(self, deadline: float) -> int:
        """End the worker by its process group and reap it; return its status. ``deadline`` is on time.monotonic.

        SIGTERM, then SIGKILL after the grace, or sooner when only ``KILL_WAIT`` is left before the deadline. Raise
        :class:`WorkerExitAmbiguousError` when the worker is still not reaped at the deadline; calling ``stop``
        again tries again. A reaped worker is never signalled: its status is returned as it is.
        """
        status = self._end(deadline, "stopped", "Voices stopped the speech engine.")
        if self._turn.acquire(blocking=False):
            try:
                self._close()
            finally:
                self._turn.release()
        return status

    def _greet(self, within: float) -> None:
        with self._exchanging():
            self.hello = self._exchange(None, within, self._check_hello)

    def _check_hello(self, frame: Frame) -> Frame:
        hello = protocol.check_hello(frame)
        if hello["pid"] != self.pid or hello["pgid"] != self.pid:
            raise _Broken("introduced itself as another process or group than the one Voices started")
        return hello

    @contextmanager
    def _exchanging(self) -> Iterator[None]:
        with self._turn:
            try:
                self._require_running()
                yield
            finally:
                if self._status is not None:
                    self._close()

    def _exchange(self, line: bytes | None, timeout: float, check: Callable[[Frame], Frame]) -> Frame:
        """Send ``line`` (when given), then read one frame and validate it with ``check``, within ``timeout``."""
        deadline = time.monotonic() + timeout
        try:
            self._quiet()
            if line is not None:
                self._send(line, deadline)
            answer = check(protocol.decode(self._line(deadline)))
            if self._buffer:
                raise _Broken("sent more than one answer")
        except _Closed:
            self._closed(None, None)
        except _Overdue:
            self._fail("overdue", f"The speech engine did not answer within {timeout:g} s, so Voices stopped it.")
        except _Broken as broken:
            self._fail("broke_protocol", f"The speech engine {broken}, so Voices stopped it.")
        except protocol.FrameError as error:
            reason = "The speech engine sent something that is not a valid answer, so Voices stopped it."
            self._fail("broke_protocol", reason, detail=str(error))
        fatal = _fatal_code(answer)
        if fatal is not None:
            self._closed(fatal, answer["message"])
        return answer

    def _require_running(self) -> None:
        """Raise how the worker ended once it is ending; an ending under way (a stop elsewhere) is waited for."""
        with self._ending_lock:
            pass
        with self._state:
            ending, status, lost = self._ending, self._status, self._lost
        if status is not None:
            raise self._gone()
        if ending is not None or lost:
            raise self._ambiguous()

    def _quiet(self) -> None:
        """Refuse whatever the worker sent while nothing was asked of it; notice when it has gone."""
        if self._buffer:
            raise _Broken("spoke when nothing was asked of it")
        if self._readable.select(0):
            if not os.read(self._output.fileno(), _CHUNK):
                raise _Closed
            raise _Broken("spoke when nothing was asked of it")

    def _send(self, line: bytes, deadline: float) -> None:
        view = memoryview(line)
        while view:
            try:
                view = view[os.write(self._input.fileno(), view) :]
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _Overdue from None
                self._writable.select(remaining)
            except BrokenPipeError:
                raise _Closed from None

    def _line(self, deadline: float) -> bytes:
        while (end := self._buffer.find(b"\n")) < 0:
            if len(self._buffer) >= protocol.MAX_FRAME_BYTES:
                raise _Broken("sent a message longer than the protocol allows")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Overdue
            if not self._readable.select(remaining):
                continue
            chunk = os.read(self._output.fileno(), _CHUNK)
            if not chunk:
                raise _Closed
            self._buffer += chunk
        line, self._buffer = self._buffer[: end + 1], self._buffer[end + 1 :]
        return line

    def _closed(self, fatal_code: str | None, detail: str | None) -> NoReturn:
        """The worker closed its pipe or said it would exit: give it the grace to exit by itself, else end it."""
        if self._reap_until(time.monotonic() + self._grace) is not None:
            self._decide("exited", None, fatal_code, detail)
            raise self._gone()
        what = "closed its connection" if fatal_code is None else "said it would stop"
        reason = f"The speech engine {what} but kept running, so Voices stopped it."
        self._fail("broke_protocol", reason, fatal_code, detail)

    def _fail(
        self, ending: WorkerEnding, reason: str, fatal_code: str | None = None, detail: str | None = None
    ) -> NoReturn:
        """End a worker that broke the protocol or missed its deadline, then raise how it ended."""
        self._end(time.monotonic() + self._grace + KILL_WAIT, ending, reason, fatal_code, detail)
        raise self._gone()

    def _decide(
        self, ending: WorkerEnding, reason: str | None, fatal_code: str | None = None, detail: str | None = None
    ) -> None:
        """Record why the worker ends; the first account given stands."""
        with self._state:
            if self._ending is None:
                self._ending = (ending, reason, fatal_code, detail)

    def _end(
        self,
        deadline: float,
        ending: WorkerEnding,
        reason: str,
        fatal_code: str | None = None,
        detail: str | None = None,
    ) -> int:
        """SIGTERM, then SIGKILL once the grace is over or only ``KILL_WAIT`` is left before ``deadline``; reap."""
        with self._ending_lock:
            self._decide(ending, reason, fatal_code, detail)
            return self._finish(deadline)

    def _finish(self, deadline: float) -> int:
        now = time.monotonic()
        self._signal(signal.SIGTERM)
        status = self._reap_until(min(now + self._grace, max(now, deadline - KILL_WAIT)))
        if status is None:
            self._signal(signal.SIGKILL)
            status = self._reap_until(deadline)
        if status is None:
            raise self._ambiguous()
        return status

    def _signal(self, number: signal.Signals) -> None:
        with self._state:
            if self._status is None and not self._lost:
                try:
                    _killpg(self.pid, number)
                except ProcessLookupError, PermissionError:
                    pass  # Only the unreaped leader is left; macOS answers EPERM for such a group.

    def _reap_until(self, deadline: float) -> int | None:
        """Reap the worker once it has ended, checking until ``deadline``; None while it runs or cannot be reaped."""
        while True:
            with self._state:
                if self._status is None and not self._lost:
                    try:
                        pid, raw = _waitpid(self.pid, os.WNOHANG)
                    except ChildProcessError:
                        self._lost = True  # Reaped elsewhere: its id may be reused, so it is never signalled again.
                    else:
                        if pid == self.pid:
                            self._status = os.waitstatus_to_exitcode(raw)
                            self._process.returncode = self._status
                status, lost = self._status, self._lost
            remaining = deadline - time.monotonic()
            if status is not None or lost or remaining <= 0:
                return status
            time.sleep(min(_POLL, remaining))

    def _gone(self) -> WorkerGoneError:
        ending, reason, fatal_code, detail = self._ending or ("exited", None, None, None)
        if reason is None:
            reason = _exit_reason(self._status, fatal_code)
        return WorkerGoneError(reason, ending=ending, status=self._status, fatal_code=fatal_code, detail=detail)

    def _ambiguous(self) -> WorkerExitAmbiguousError:
        message = (
            f"Voices could not confirm that its speech engine (process {self.pid}) stopped, "
            "so it keeps the GPU reserved until that is settled."
        )
        return WorkerExitAmbiguousError(message, pid=self.pid, stop=self.stop)

    def _close(self) -> None:
        """Let go of the pipes of a reaped worker; the caller holds the turn."""
        if self._input.closed:
            return
        for selector in (self._readable, self._writable):
            selector.close()
        for pipe in (self._input, self._output):
            pipe.close()


def _reply(request: Frame, frame: Frame) -> Frame:
    if "event" not in frame and "id" in frame and frame["id"] != request["id"]:
        raise _Broken("answered a request it was not asked")
    return protocol.check_reply(request, frame)


def _fatal_code(answer: Frame) -> str | None:
    """The code of an answer after which the worker exits: a ``fatal`` event, or a fatal reply."""
    if answer.get("event") == "fatal" or (answer.get("ok") is False and answer["code"] in protocol.FATAL_REPLIES):
        return answer["code"]
    return None


def _exit_reason(status: int | None, fatal_code: str | None) -> str:
    if fatal_code is not None:
        return _EXITS[_FATAL_EXITS[fatal_code]]
    if status is not None and status < 0:
        return f"Something outside Voices ended the speech engine ({signal.Signals(-status).name})."
    return _EXITS.get(status or 0, f"The speech engine stopped with exit status {status}.")
