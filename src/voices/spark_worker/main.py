"""The DGX Spark GPU worker: the one process that imports Torch, serving the service one call at a time.

The service starts it as ``<engine python> -I -B -S main.py <engines.py> <procs-fd> <cgroup>`` as a direct child
leading its own process group, with the worker's private root as working directory and ``procs-fd`` open on its
grant's ``<cgroup>/cgroup.procs``. Its first act, before it says anything and before any site or engine code runs, is
to place itself in that cgroup and set ``no_new_privs`` (``confine.py``); a worker that cannot exits 2 without a
``hello``. Until ``open`` it has imported only the standard library and this folder's ``protocol.py`` and
``confine.py``, loaded by path because ``-I`` puts no Voices code on the path, and ``-S`` keeps the engine
environment's site packages (their ``.pth`` files and ``sitecustomize``) from running, so nothing can open CUDA: it
says ``hello`` and blocks on its pipe while the service binds it to its GPU-slot grant. End of input there exits 0
without reading the engines module. After ``open`` it initialises site, runs that module and answers requests in
order until end of input, ``cuda_fatal``, a misbehaving engine or a bad frame. It installs no signal handler.

The real stdin and stdout carry frames alone. They move to private descriptors first; fd 1 then points at stderr
and fd 0 at /dev/null, so whatever an engine prints or reads never touches a frame. A call's files are opened by
base name from their directory's descriptor without following links: it reads only the input it is named, and
creates only ``out.wav`` in its call's directory. It starts no process, downloads nothing and retries nothing.
"""

import hashlib
import io
import os
import platform
import signal
import site
import stat
import sys
import time
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from types import ModuleType
from typing import TYPE_CHECKING, Any, BinaryIO, cast

_SOURCES: dict[str, bytes] = {}


def _load(path: str, name: str) -> ModuleType:
    """Execute one file as a module and keep the exact bytes executed, for the worker's source identity."""
    with open(path, "rb") as handle:
        source = handle.read()
    module = ModuleType(name)
    module.__file__ = path
    sys.modules[name] = module
    exec(compile(source, path, "exec", dont_inherit=True), module.__dict__)
    _SOURCES[name] = source
    return module


_HERE = os.path.dirname(os.path.abspath(__file__))
if TYPE_CHECKING:
    from . import confine, protocol
else:  # Bound by name so that the imports above stay the one declaration type checkers see.
    globals()["protocol"] = _load(os.path.join(_HERE, "protocol.py"), "spark_worker_protocol")
    globals()["confine"] = _load(os.path.join(_HERE, "confine.py"), "spark_worker_confine")

Frame = dict[str, Any]
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_INPUT = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK  # A FIFO in place of a file must not block the worker.
_OUTPUT = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


class StreamLost(Exception):
    """The service no longer reads the worker's frames."""


class Refusal(Exception):
    """A request the worker can read but refuses; it keeps serving."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


def _claim_streams() -> tuple[int, int]:
    """Keep the real stdout and stdin for frames alone; fd 1 becomes stderr and fd 0 /dev/null."""
    frames, requests = os.dup(1), os.dup(0)
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    if isinstance(sys.stdout, io.TextIOWrapper):  # Engine prints reach the log as they happen.
        cast("io.TextIOWrapper[Any]", sys.stdout).reconfigure(line_buffering=True)
    return frames, requests


def _open(name: str, flags: int, directory: int, code: str, what: str) -> int:
    try:
        return os.open(name, flags, 0o600, dir_fd=directory)
    except OSError as error:
        raise Refusal(code, f"{what} {name!r} is missing, a link or not plain: {error.strerror}") from error


def _read(name: str, directory: int, sha256: str, what: str) -> bytes:
    """Read a regular file named by base name and check it against the SHA-256 it was sent with."""
    with os.fdopen(_open(name, _INPUT, directory, "input_unusable", what), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= protocol.MAX_AUDIO_BYTES:
            raise Refusal(
                "input_unusable", f"{what} {name!r} is not a regular file of 1 to {protocol.MAX_AUDIO_BYTES} bytes"
            )
        data = handle.read(protocol.MAX_AUDIO_BYTES + 1)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise Refusal("input_unusable", f"{what} {name!r} differs from its SHA-256")
    return data


class Attempt:
    """One call's directory ``calls/<call>``, reached from the root without following links."""

    def __init__(self, root: int, call: str) -> None:
        calls = _open(protocol.CALLS, _DIRECTORY, root, "attempt_unusable", "calls folder")
        try:
            self.fd = _open(call, _DIRECTORY, calls, "attempt_unusable", "call folder")
        finally:
            os.close(calls)
        self.out: int | None = None

    def read(self, name: str, sha256: str) -> bytes:
        audio = _read(name, self.fd, sha256, "call input")
        if len(audio) % 4:
            raise Refusal("input_unusable", f"call input {name!r} is not whole float32 samples")
        return audio

    def reserve(self) -> None:
        """Create ``out.wav`` before the engine runs, so a taken name costs no GPU work."""
        self.out = _open(protocol.OUT_WAV, _OUTPUT, self.fd, "attempt_unusable", "call output")

    def write(self, output: object) -> dict[str, object]:
        """Write an engine's ``(samples, sample_rate, facts)`` as the call's float32 WAV."""
        samples, rate, facts = cast(tuple[object, object, Mapping[str, object]], output)
        if not isinstance(samples, bytes) or len(samples) % 4 or not 0 < len(samples) <= protocol.MAX_AUDIO_BYTES:
            raise protocol.FrameError("engine samples must be 1 or more whole float32 values, within the bound")
        if type(rate) is not int or not 8_000 <= rate <= 192_000:
            raise protocol.FrameError("engine sample rate must be an integer from 8000 to 192000")
        header = protocol.float_wav_header(len(samples) // 4, rate)
        assert self.out is not None
        try:
            with os.fdopen(os.dup(self.out), "wb") as handle:
                handle.write(header)
                handle.write(samples)
        except OSError as error:
            raise Refusal("attempt_unusable", f"call output could not be written: {error.strerror}") from error
        digest = hashlib.sha256(header + samples).hexdigest()
        result: Frame = {"audio": protocol.OUT_WAV, "sha256": digest, "sample_rate": rate, "samples": len(samples) // 4}
        return {**result, "facts": dict(facts)}

    def close(self, keep: bool) -> None:
        if self.out is not None:
            os.close(self.out)
            if not keep:
                os.unlink(protocol.OUT_WAV, dir_fd=self.fd)
        os.close(self.fd)


class Frames:
    """The private descriptor that was stdout: every frame the worker writes, whole."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    def send(self, line: bytes) -> None:
        view = memoryview(line)
        try:
            while view:
                view = view[os.write(self.fd, view) :]
        except OSError as error:
            raise StreamLost(str(error)) from error

    def fatal(self, code: str, text: str) -> None:
        self.send(protocol.encode({"event": "fatal", "code": code, "message": protocol.message(text)}))


class Worker:
    """Answers requests after ``open``, one at a time, with the roles loaded so far."""

    def __init__(self, engine: protocol.Engine, out: Frames, root: int) -> None:
        self.engine, self.out, self.root = engine, out, root
        self.loaded: set[str] = set()
        self.started = 0.0
        self.handlers: dict[str, Callable[[Frame], bytes]] = {
            "load": self.load,
            "design": self.design,
            "clone": self.clone,
            "recognize": self.recognize,
            "align": self.align,
        }

    def serve(self, stream: BinaryIO) -> int:
        last = 0
        while True:
            try:
                frame = protocol.read_frame(stream)
                if frame is None:
                    return 0
                request = protocol.check_request(frame)
                if request["op"] == "open" or request["id"] <= last:
                    raise protocol.FrameError("after open, every request needs an id above the last one")
            except protocol.FrameError as error:
                self.out.fatal("bad_frame", str(error))
                return protocol.EXIT_BAD_FRAME
            last = request["id"]
            line, status = self.answer(request)
            self.out.send(line)
            if status is not None:
                return status

    def answer(self, request: Frame) -> tuple[bytes, int | None]:
        """Return the reply line and, when the worker must exit after sending it, its exit status."""
        self.started = time.monotonic()
        try:
            return self.handlers[request["op"]](request), None
        except Refusal as refusal:
            return self._refusal(request, refusal.code, str(refusal)), None
        except protocol.FrameTooLarge as error:
            return self._refusal(request, "result_too_large", str(error)), None
        except Exception as error:
            code = protocol.engine_code(error)
            if code is None:
                traceback.print_exc()
                code, error_text = "engine_failed", f"{type(error).__name__}: {error}"
            else:
                error_text = str(error)
            return self._refusal(request, code, error_text), protocol.FATAL_REPLIES.get(code)

    def _refusal(self, request: Frame, code: str, text: str) -> bytes:
        reply: Frame = {"id": request["id"], "ok": False, "code": code, "message": protocol.message(text)}
        return protocol.encode(protocol.check_reply(request, reply))

    def _finish(self, request: Frame, result: Mapping[str, object]) -> bytes:
        reply: Frame = {"id": request["id"], "ok": True, **result, "seconds": time.monotonic() - self.started}
        return protocol.encode(protocol.check_reply(request, reply))

    @contextmanager
    def _attempt(self, request: Frame) -> Iterator[Attempt]:
        """The call's directory, for a role already loaded; its ``out.wav`` survives only a valid reply."""
        role = protocol.CALL_ROLES[request["op"]]
        if role not in self.loaded:
            raise Refusal("not_loaded", f"{request['op']} needs the {role} role loaded first")
        attempt = Attempt(self.root, request["call"])
        keep = False
        try:
            yield attempt
            keep = True
        finally:
            attempt.close(keep)

    def load(self, request: Frame) -> bytes:
        role, snapshot = request["role"], request["snapshot"]
        if role in self.loaded:
            raise Refusal("already_loaded", f"the {role} role is already loaded in this worker")
        if not os.path.isfile(os.path.join(snapshot, "config.json")):
            raise Refusal("snapshot_unusable", f"{snapshot} holds no config.json")
        facts = self.engine.load(
            role=role,
            model_id=request["model_id"],
            revision=request["revision"],
            snapshot=snapshot,
            loop=request["loop"],
        )
        line = self._finish(request, {"facts": dict(facts)})
        self.loaded.add(role)
        return line

    def design(self, request: Frame) -> bytes:
        with self._attempt(request) as attempt:
            attempt.reserve()
            output = self.engine.design(
                text=request["text"], instruct=request["instruct"], language=request["language"]
            )
            return self._finish(request, attempt.write(output))

    def clone(self, request: Frame) -> bytes:
        with self._attempt(request) as attempt:
            refs = _open(protocol.REFS, _DIRECTORY, self.root, "input_unusable", "references folder")
            try:
                ref_bytes = _read(request["ref"], refs, request["ref_sha256"], "reference")
            finally:
                os.close(refs)
            attempt.reserve()
            output = self.engine.clone(
                text=request["text"],
                language=request["language"],
                ref=ref_bytes,
                ref_text=request["ref_text"],
            )
            echoes = {"ref_sha256": request["ref_sha256"], "ref_text_sha256": request["ref_text_sha256"]}
            return self._finish(request, {**attempt.write(output), **echoes})

    def recognize(self, request: Frame) -> bytes:
        with self._attempt(request) as attempt:
            audio = attempt.read(request["audio"], request["audio_sha256"])
            transcript, facts = self.engine.recognize(audio=audio, language=request["language"])
            result: Frame = {"transcript": transcript, "audio_sha256": request["audio_sha256"], "facts": dict(facts)}
            return self._finish(request, result)

    def align(self, request: Frame) -> bytes:
        with self._attempt(request) as attempt:
            audio = attempt.read(request["audio"], request["audio_sha256"])
            words, facts = self.engine.align(audio=audio, text=request["text"], language=request["language"])
            timed: list[Frame] = [{"text": text, "start": start, "end": end} for text, start, end in words]
            return self._finish(
                request, {"words": timed, "audio_sha256": request["audio_sha256"], "facts": dict(facts)}
            )


def _open_engine(path: str, grant: str) -> tuple[protocol.Engine, bytes]:
    """Initialise site, which ``-S`` deferred to here, then run the engines module, open its engine and return it with
    the ``ready`` line naming what it runs on."""
    site.main()  # The engine environment's site-packages, its .pth files and sitecustomize: only now.
    module = _load(path, "spark_worker_engines")
    engine = cast(Callable[[], protocol.Engine], getattr(module, "open_engine"))()
    identity = dict(engine.identity())
    if identity.keys() != {"packages", "cuda", "device"}:
        raise protocol.FrameError(f"engine identity must name packages, cuda and device, not {sorted(identity)}")
    with open(__file__, "rb") as handle:
        source = handle.read()
    for name in ("spark_worker_protocol", "spark_worker_confine", "spark_worker_engines"):
        source += _SOURCES[name]
    ready: Frame = {"event": "ready", "grant": grant, "executable": sys.executable, **identity}
    ready["source_sha256"] = hashlib.sha256(source).hexdigest()
    return engine, protocol.encode(protocol.check_open_answer(ready, grant))


def _usage() -> str | None:
    if not (sys.flags.isolated and sys.flags.dont_write_bytecode and sys.flags.no_site):
        return "start it with -I -B -S"
    if (
        len(sys.argv) != 4
        or not os.path.isabs(sys.argv[1])
        or not sys.argv[2].isdecimal()
        or not sys.argv[3].startswith("/")
        or "\n" in sys.argv[3]
    ):
        return "pass it the engines module by absolute path, its cgroup's cgroup.procs descriptor and that cgroup"
    return None


def _place() -> str | None:
    """Place this process in its grant's cgroup and set ``no_new_privs``: the worker's first act. Why not, or None."""
    try:
        confine.place_self_and_confine(int(sys.argv[2]), sys.argv[3])
    except (confine.ConfinementError, OSError) as error:
        return f"it could not place and confine itself ({error})"
    return None


def _run(out: Frames, stream: BinaryIO, root: int) -> int:
    hello: Frame = {"v": protocol.VERSION, "event": "hello", "pid": os.getpid(), "pgid": os.getpgid(0)}
    out.send(protocol.encode(protocol.check_hello({**hello, "python": platform.python_version()})))
    try:
        frame = protocol.read_frame(stream)
        if frame is None:
            return 0
        request = protocol.check_request(frame)
        if request["op"] != "open":
            raise protocol.FrameError(f"the first request must be open, not {request['op']}")
    except protocol.FrameError as error:
        out.fatal("bad_frame", str(error))
        return protocol.EXIT_BAD_FRAME
    try:
        engine, ready = _open_engine(sys.argv[1], request["grant"])
    except Exception as error:
        traceback.print_exc()
        out.fatal("engine_unavailable", f"{type(error).__name__}: {error}")
        return protocol.EXIT_ENGINE_UNAVAILABLE
    out.send(ready)
    return Worker(engine, out, root).serve(stream)


def main() -> int:
    problem = _usage() or _place()
    frames, requests = _claim_streams()
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    root = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    info = os.fstat(root)
    if problem is None and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        problem = "its working directory, the worker's root, must be its user's and private (mode 0700)"
    if problem is not None:
        print(f"Voices Spark worker not started: {problem}.", file=sys.stderr)
        return protocol.EXIT_USAGE
    with os.fdopen(requests, "rb") as stream:
        try:
            return _run(Frames(frames), stream, root)
        except StreamLost:
            return protocol.EXIT_STREAM_LOST


if __name__ == "__main__":
    status = main()
    for stream in (sys.stdout, sys.stderr):
        stream.flush()
    os._exit(status)  # Never wait on an engine's own exit handlers; the driver frees the device with the process.
