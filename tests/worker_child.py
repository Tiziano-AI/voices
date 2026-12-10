"""Drive the real DGX Spark worker as the service will: a child started with `-I -B -S` in its own process group,
its private root as working directory, frames on its stdin and its real stdout, and a descriptor open on its grant's
`cgroup.procs`, through which it places itself before it says anything.

The child runs on the interpreter running the tests, not the engine environment's CPython 3.14, and on the fake
engines in `fakes/fake_engines.py` unless a test names the shipped `engines.py`. This Mac has no cgroups, so the
child starts through `worker_launch.py`, which stands in for the kernel records the worker's confinement reads and
then runs `main.py` unchanged; its `cgroup.procs` is a plain file beside the root.
"""

import hashlib
import json
import os
import select
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fakes import hub

from voices.catalog import SPARK
from voices.checkpoints import snapshot_folder
from voices.spark_worker import protocol

WORKER_DIR = Path(protocol.__file__).parent
WORKER = WORKER_DIR / "main.py"
LAUNCH = Path(__file__).with_name("worker_launch.py")
CGROUP = "/user.slice/user-1001.slice/user@1001.service/app.slice/voices.service/worker-voices-0f1e2d3c"
SHIPPED_ENGINES = WORKER_DIR / "engines.py"
FAKE_ENGINES = Path(__file__).parent / "fakes" / "fake_engines.py"
GRANT = "voices-0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
TIMEOUT = 20.0


def make_root(tmp_path: Path) -> Path:
    """A private worker root with its `calls` and `refs` folders, as the service lays it out."""
    root = tmp_path / "worker"
    for folder in (root, root / "calls", root / "refs"):
        folder.mkdir(mode=0o700)
        folder.chmod(0o700)
    return root


def call_dir(root: Path, call: str) -> Path:
    folder = root / "calls" / call
    folder.mkdir(mode=0o700)
    return folder


def float32(count: int) -> bytes:
    return struct.pack(f"<{count}f", *(index / count for index in range(count)))


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot(tmp_path: Path, role: str) -> Path:
    """The whole snapshot of the Spark's pinned checkpoint for a role in ``tmp_path/hub``, laid out as the hub lays
    one out (:mod:`fakes.hub`) the first time it is asked for."""
    pin = SPARK.pins[role]
    folder = snapshot_folder(tmp_path / "hub", pin)
    if not folder.is_dir():
        hub.whole(tmp_path / "hub", pin)
    return folder


def load(request_id: int, tmp_path: Path, role: str, loop: str | None = "faster") -> dict[str, Any]:
    pin = SPARK.pins[role]
    return {
        "op": "load",
        "id": request_id,
        "role": role,
        "model_id": pin.model_id,
        "revision": pin.revision,
        "snapshot": str(snapshot(tmp_path, role)),
        "loop": loop if role in ("design", "base") else None,
    }


def design(request_id: int, call: str) -> dict[str, Any]:
    return {
        "op": "design",
        "id": request_id,
        "call": call,
        "text": "Hello.",
        "instruct": "Warm.",
        "language": "English",
    }


def recognize(request_id: int, call: str, audio: bytes, name: str = "input.f32") -> dict[str, Any]:
    return {
        "op": "recognize",
        "id": request_id,
        "call": call,
        "audio": name,
        "audio_sha256": sha256(audio),
        "language": "English",
    }


def clone(request_id: int, call: str, reference: bytes, ref_text: str = "Reference words.") -> dict[str, Any]:
    return {
        "op": "clone",
        "id": request_id,
        "call": call,
        "text": "Say this.",
        "language": "Italian",
        "ref": f"ref-{sha256(reference)}.wav",
        "ref_sha256": sha256(reference),
        "ref_text": ref_text,
        "ref_text_sha256": sha256(ref_text.encode()),
    }


class WorkerChild:
    """One worker process, its frames read with a deadline and its stderr kept in a file beside its root."""

    def __init__(
        self,
        root: Path,
        *,
        engines: Path = FAKE_ENGINES,
        plan: dict[str, Any] | None = None,
        flags: tuple[str, ...] = ("-I", "-B", "-S"),
        arguments: list[str] | None = None,
        python: Path = Path(sys.executable),
        procs_flags: int = os.O_WRONLY,
    ) -> None:
        """Start the worker with ``arguments`` after ``main.py``, ``{fd}`` standing for the descriptor (by default
        ``engines``, the descriptor and :data:`CGROUP`); ``procs_flags`` opens that descriptor."""
        if plan is not None:
            (root / "fake-engine.json").write_text(json.dumps(plan))
        self.root = root
        self.stderr_path = root.parent / "worker-stderr.log"
        self.procs = root.parent / "cgroup.procs"
        self.procs.write_text("")
        procs = os.open(self.procs, procs_flags | os.O_CLOEXEC)
        given = [str(engines), "{fd}", CGROUP] if arguments is None else arguments
        given = [argument.replace("{fd}", str(procs)) for argument in given]
        try:
            with self.stderr_path.open("wb") as stderr:
                self.process = subprocess.Popen(
                    [str(python), *flags, str(LAUNCH), str(self.procs), str(WORKER), *given],
                    cwd=root,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=stderr,
                    process_group=0,
                    env={},
                    pass_fds=(procs,),
                )
        finally:
            os.close(procs)
        self._pending = b""

    def write(self, raw: bytes) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(raw)
        self.process.stdin.flush()

    def send(self, *frames: dict[str, Any]) -> None:
        self.write(b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))

    def close_input(self) -> None:
        assert self.process.stdin is not None
        try:
            self.process.stdin.close()
        except BrokenPipeError:  # The worker already left; what it wrote is still to be read.
            pass

    def line(self) -> bytes | None:
        """The next line on the worker's stdout, or None once it closed; fails the test after the deadline."""
        assert self.process.stdout is not None
        descriptor = self.process.stdout.fileno()
        deadline = time.monotonic() + TIMEOUT
        while b"\n" not in self._pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([descriptor], [], [], remaining)[0]:
                raise AssertionError(f"worker sent no line within {TIMEOUT} s; stderr: {self.stderr()}")
            chunk = os.read(descriptor, 1 << 20)
            if not chunk:
                if self._pending:
                    raise AssertionError(f"worker stdout ended inside a line: {self._pending[:200]!r}")
                return None
            self._pending += chunk
        line, _, self._pending = self._pending.partition(b"\n")
        return line + b"\n"

    def frame(self) -> dict[str, Any]:
        line = self.line()
        assert line is not None, f"worker closed its stdout; stderr: {self.stderr()}"
        return protocol.decode(line)

    def open(self) -> dict[str, Any]:
        """Read hello, open the grant and return the checked `ready` event."""
        protocol.check_hello(self.frame())
        return self.open_after_hello()

    def open_after_hello(self) -> dict[str, Any]:
        """Open the grant once hello was read and return the checked `ready` event."""
        self.send({"op": "open", "grant": GRANT})
        ready = protocol.check_open_answer(self.frame(), GRANT)
        assert ready["event"] == "ready", ready
        return ready

    def ask(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send one request and return its reply, checked as the service will check it."""
        self.send(request)
        return protocol.check_reply(request, self.frame())

    def wait(self) -> int:
        return self.process.wait(timeout=TIMEOUT)

    def finish(self) -> int:
        """Wait for the exit and require that nothing followed the last frame read."""
        status = self.wait()
        assert self.line() is None
        return status

    def stderr(self) -> str:
        return self.stderr_path.read_text(errors="replace")

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None and not stream.closed:
                stream.close()


def engine_log(root: Path) -> list[dict[str, Any]]:
    """What reached the fake engine, in order; empty when its module never ran."""
    log = root / "fake-engine.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
