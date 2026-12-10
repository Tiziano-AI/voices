"""How the living DGX Spark service starts its one worker, and the two frame pipes it keeps to it.

:func:`start` clears what an earlier worker left in the private root, makes both pipes, hands the worker's ends to
:meth:`~voices.spark.custody.launch.Launch.start` (which closes them) and keeps its own: the job thread writes
requests into the worker's stdin and reads its frames from the worker's stdout, one exchange at a time, each within
its own deadline. The pipes never signal, wait for or reap the worker: only the custodian ends it. A worker the
custodian ended closes its stdout, so a read under way sees end of file and the lane asks custody why.
``docs/spark-worker.md`` owns the frames.
"""

import os
import selectors
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Final

from voices.domain.errors import VoicesError
from voices.spark.custody.launch import Launch
from voices.spark.lane_setup import WorkerSetup
from voices.spark.worker_root import TMP, prepare_root, worker_environment
from voices.spark_worker import protocol
from voices.spark_worker.protocol import Frame
from voices.store import durable

_CHUNK: Final = 64 * 1024
_LEFTOVERS: Final = (protocol.CALLS, protocol.REFS, TMP)  # What an earlier worker left in the root.


class PipeEnded(Exception):
    """The exchange ended without a valid answer; ``reason`` completes "The speech engine ..."."""

    def __init__(self, reason: str, *, overdue: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.overdue = overdue


class WorkerPipe:
    """The service's ends of one worker's pipes: ``requests`` is written, ``frames`` read; ``pid`` is its leader."""

    def __init__(self, requests: int, frames: int, pid: int) -> None:
        self.pid = pid
        self.introduced: Frame | None = None  # Its hello, once read.
        self._requests = requests
        self._frames = frames
        self._buffer = b""
        self._last_id = 0
        os.set_blocking(requests, False)
        self._readable = selectors.DefaultSelector()
        self._readable.register(frames, selectors.EVENT_READ)
        self._writable = selectors.DefaultSelector()
        self._writable.register(requests, selectors.EVENT_WRITE)

    def hello(self, within: float) -> Frame:
        """The worker's unasked ``hello``, naming the leader as both its process and its group."""
        hello = self._answer(time.monotonic() + within, within, protocol.check_hello)
        if hello["pid"] != self.pid or hello["pgid"] != self.pid:
            raise PipeEnded("introduced itself as another process or group than the one Voices started")
        self.introduced = hello
        return hello

    def open(self, grant: str, within: float) -> Frame:
        """Open the barrier for ``grant``; the worker's ``ready``, or its ``fatal`` (it then exits)."""
        line = protocol.encode(protocol.check_request({"op": "open", "grant": grant}))
        return self._exchange(line, within, lambda frame: protocol.check_open_answer(frame, grant))

    def request(self, frame: Frame, within: float) -> Frame:
        """Send one request (any but ``open``, without ``id``; ids are given here, rising) and return its reply."""
        if "id" in frame or frame.get("op") == "open":
            raise ValueError("A request carries no id, and only open() opens the barrier.")
        request = protocol.check_request({**frame, "id": self._last_id + 1})
        self._last_id = request["id"]
        return self._exchange(protocol.encode(request), within, lambda reply: _reply(request, reply))

    def close(self) -> None:
        for selector in (self._readable, self._writable):
            selector.close()
        for fd in (self._requests, self._frames):
            try:
                os.close(fd)
            except OSError:
                pass

    def _exchange(self, line: bytes, within: float, check: Callable[[Frame], Frame]) -> Frame:
        deadline = time.monotonic() + within
        if self._buffer or self._readable.select(0):
            if not self._buffer and not os.read(self._frames, _CHUNK):
                raise PipeEnded("closed its connection")
            raise PipeEnded("spoke when nothing was asked of it")
        view = memoryview(line)
        while view:
            try:
                view = view[os.write(self._requests, view) :]
            except BlockingIOError:
                self._wait(self._writable, deadline, within)
            except BrokenPipeError:
                raise PipeEnded("closed its connection") from None
        answer = self._answer(deadline, within, check)
        if self._buffer:
            raise PipeEnded("sent more than one answer")
        return answer

    def _answer(self, deadline: float, within: float, check: Callable[[Frame], Frame]) -> Frame:
        """Read one frame by ``deadline`` and validate it with ``check``."""
        try:
            while (end := self._buffer.find(b"\n")) < 0:
                if len(self._buffer) >= protocol.MAX_FRAME_BYTES:
                    raise PipeEnded("sent a message longer than the protocol allows")
                self._wait(self._readable, deadline, within)
                chunk = os.read(self._frames, _CHUNK)
                if not chunk:
                    raise PipeEnded("closed its connection")
                self._buffer += chunk
            line, self._buffer = self._buffer[: end + 1], self._buffer[end + 1 :]
            return check(protocol.decode(line))
        except protocol.FrameError as error:
            raise PipeEnded(f"sent something that is not a valid answer ({error})") from None

    def _wait(self, selector: selectors.BaseSelector, deadline: float, within: float) -> None:
        left = deadline - time.monotonic()
        if left <= 0 or not selector.select(left):
            raise PipeEnded(f"did not answer within {within:g} s", overdue=True)


def start(launch: Launch, setup: WorkerSetup) -> WorkerPipe:
    """Start the admitted ``launch`` as ``setup`` says, on two fresh pipes, in a cleared private root."""
    fds: list[int] = []
    try:
        prepare_root(setup.root)
        root = durable.open_directory(setup.root)
        try:
            for name in _LEFTOVERS:
                _empty(root, name)
        finally:
            os.close(root)
        env = worker_environment(setup.root)
        requests_read, requests = os.pipe()
        fds.extend((requests_read, requests))
        frames, frames_write = os.pipe()
        fds.extend((frames, frames_write))
    except (VoicesError, OSError) as error:
        for fd in fds:
            with suppress(OSError):
                os.close(fd)
        launch.not_started(str(error))
    except BaseException:
        for fd in fds:
            with suppress(OSError):
                os.close(fd)
        raise
    try:
        pid = launch.start(
            setup.python, setup.main, str(setup.engines), cwd=setup.root, env=env,
            stdin=requests_read, stdout=frames_write, stderr=setup.stderr, pass_fds=(setup.lock_fd,),
        )  # fmt: skip
    except BaseException:
        os.close(requests)
        os.close(frames)
        raise
    try:
        return WorkerPipe(requests, frames, pid)
    except BaseException:
        os.close(requests)
        os.close(frames)
        raise


def fatal(answer: Frame) -> bool:
    """Whether the worker exits after this answer: a ``fatal`` event, or a fatal reply."""
    return answer.get("event") == "fatal" or (answer.get("ok") is False and answer["code"] in protocol.FATAL_REPLIES)


def _reply(request: Frame, frame: Frame) -> Frame:
    if "event" not in frame and "id" in frame and frame["id"] != request["id"]:
        raise protocol.FrameError("it answered a request it was not asked")
    return protocol.check_reply(request, frame)


def _empty(root: int, name: str) -> None:
    folder = durable.open_directory(name, dir_fd=root)
    try:
        for child in sorted(os.listdir(folder)):
            if durable.is_directory(durable.entry(folder, child)):
                durable.remove_tree(folder, child)
            else:
                durable.unlink(folder, child)
    finally:
        os.close(folder)
