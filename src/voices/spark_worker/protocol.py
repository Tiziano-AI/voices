"""Worker protocol v1: the frames between the DGX Spark service and its one GPU worker, and the files they name.

The service imports this module as ``voices.spark_worker.protocol``; the worker, which runs on the engine
environment's CPython 3.14 with ``-I -B -S`` and never imports Voices, loads it by path. So it imports only the
standard library, stays valid Python 3.14, and both sides validate every frame with the same checks.

A frame is one UTF-8 JSON object on one line of at most ``MAX_FRAME_BYTES`` with its newline: string keys, at most
``MAX_DEPTH`` levels deep, finite numbers, integers of at most ``MAX_INTEGER_DIGITS`` digits, no duplicate key and no
key its kind does not define. Anything else, in either direction, is a :class:`FrameError`. The worker says
``hello`` and blocks; once the service has bound it to a GPU-slot grant it sends ``open``, and only then does the
worker import its engine and answer ``ready`` (or ``fatal``). Each later request carries an ``id`` above the last and
is answered before the next is read, with ``ok: true`` and the result or ``ok: false`` and a code. Audio travels as
files under the worker's root, named by base name only: a call's input and its ``out.wav`` in ``calls/<call>/``,
references as ``refs/ref-<sha256>.wav``.
"""

import hashlib
import json
import math
import os
import re
import struct
from collections.abc import Callable, Mapping, Sequence
from typing import Any, BinaryIO, Protocol, cast

Frame = dict[str, Any]
Fact = str | int | float | bool | None

VERSION = 1
MAX_FRAME_BYTES = 1024 * 1024
MAX_DEPTH = 8  # Containers within containers; the deepest frame, an alignment's words, nests three.
MAX_INTEGER_DIGITS = 20  # No field admits more than 2**53, sixteen digits.
MAX_AUDIO_BYTES = 64 * 1024 * 1024
MAX_MESSAGE_CHARS = 1000
CALLS = "calls"
REFS = "refs"
OUT_WAV = "out.wav"
ROLES = ("design", "base", "asr", "align")
LOOPS = ("faster", "stock")
# The role each call needs loaded in the worker.
CALL_ROLES = {"design": "design", "clone": "base", "recognize": "asr", "align": "align"}

# Exit statuses: 0 is end of input; 1 is an uncaught error in the worker itself.
EXIT_USAGE = 2
EXIT_BAD_FRAME = 3
EXIT_ENGINE_UNAVAILABLE = 4
EXIT_CUDA_FATAL = 5
EXIT_ENGINE_FAILED = 6
EXIT_STREAM_LOST = 7

# Reply codes after which the worker keeps serving: its own refusals, then those an engine may raise.
WORKER_REFUSALS = frozenset(
    ("not_loaded", "already_loaded", "snapshot_unusable", "attempt_unusable", "input_unusable", "result_too_large")
)
ENGINE_REFUSALS = frozenset(("input_refused", "output_refused", "unsupported"))
# Reply codes after which the worker exits: the engine's CUDA context may be unusable, or the engine misbehaved.
FATAL_REPLIES = {"cuda_fatal": EXIT_CUDA_FATAL, "engine_failed": EXIT_ENGINE_FAILED}
# Codes of a `fatal` event, which ends the worker without answering a request id.
FATAL_EVENTS = {"bad_frame": EXIT_BAD_FRAME, "engine_unavailable": EXIT_ENGINE_UNAVAILABLE}


class FrameError(ValueError):
    """A frame or worker file that breaks protocol v1."""


class FrameTooLarge(FrameError):
    """A frame whose line would exceed ``MAX_FRAME_BYTES``."""


class Engine(Protocol):
    """What ``open_engine()`` in the engines module returns; the worker validates everything it gives back.

    Samples are mono float32 little-endian bytes. Facts are at most 32 flat values the engine reports about a
    call: settings it applied (dtype, attention, loop, sampling) and what it observed (tokens, memory). To refuse
    a call it raises an exception whose ``code`` attribute is one of ``ENGINE_REFUSALS``, or ``"cuda_fatal"`` to
    end the worker; any other exception also ends it, as ``engine_failed``.
    """

    def identity(self) -> Mapping[str, object]:
        """``packages`` (name to version), ``cuda`` (Torch's CUDA version, or None) and ``device``."""
        ...

    def load(self, *, role: str, model_id: str, revision: str, snapshot: str, loop: str | None) -> Mapping[str, Fact]:
        """Load one role from a local snapshot directory; ``loop`` is None for ``asr`` and ``align``."""
        ...

    def design(self, *, text: str, instruct: str, language: str) -> tuple[bytes, int, Mapping[str, Fact]]: ...

    def clone(self, *, text: str, language: str, ref: str, ref_text: str) -> tuple[bytes, int, Mapping[str, Fact]]:
        """Speak in the voice of the reference WAV at absolute path ``ref``, named by its content's SHA-256."""
        ...

    def recognize(self, *, audio: bytes, language: str) -> tuple[str, Mapping[str, Fact]]:
        """Recognize 16 kHz audio alone; nothing tells the engine what was said."""
        ...

    def align(
        self, *, audio: bytes, text: str, language: str
    ) -> tuple[Sequence[tuple[str, float, float]], Mapping[str, Fact]]:
        """Estimate ``(word, start, end)`` seconds of supplied text in 16 kHz audio."""
        ...


def engine_code(error: BaseException) -> str | None:
    """Return the code an engine gave the exception it raised, or None if it gave none this protocol knows."""
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and (code in ENGINE_REFUSALS or code in FATAL_REPLIES) else None


def message(text: str) -> str:
    """Bound a human message carried in a frame, escaping what UTF-8 cannot carry."""
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text if len(text) <= MAX_MESSAGE_CHARS else text[: MAX_MESSAGE_CHARS - 3] + "..."


def _plain(value: object, depth: int = 0) -> None:
    """Refuse containers nested past ``MAX_DEPTH`` and keys that are not strings, which JSON would rewrite."""
    if depth > MAX_DEPTH:
        raise FrameError(f"frame nests deeper than {MAX_DEPTH} levels")
    if isinstance(value, dict):
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise FrameError(f"frame has a key that is not a string: {key!r}")
            _plain(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in cast(Sequence[object], value):
            _plain(item, depth + 1)


def encode(frame: Mapping[str, object]) -> bytes:
    """Return one frame as its line, refusing what JSON cannot carry exactly or a line over the bound."""
    _plain(frame)
    try:
        line = json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"
    except (TypeError, ValueError, OverflowError, RecursionError) as error:  # UnicodeEncodeError is a ValueError.
        raise FrameError(f"frame cannot be encoded: {error}") from error
    if len(line) > MAX_FRAME_BYTES:
        raise FrameTooLarge(f"frame of {len(line)} bytes exceeds {MAX_FRAME_BYTES}")
    return line


def _unique(pairs: list[tuple[str, Any]]) -> Frame:
    frame = dict(pairs)
    if len(frame) != len(pairs):
        raise FrameError("frame repeats a key")
    return frame


def _no_constant(name: str) -> object:
    raise FrameError(f"frame carries {name}")


def _integer_literal(text: str) -> int:
    if len(text.lstrip("-")) > MAX_INTEGER_DIGITS:
        raise FrameError(f"frame carries an integer of more than {MAX_INTEGER_DIGITS} digits")
    return int(text)


def _float_literal(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise FrameError(f"frame carries {text[:20]}, which is not a finite number")
    return value


def decode(line: bytes) -> Frame:
    """Parse one line, newline included, into a frame object."""
    if len(line) > MAX_FRAME_BYTES or not line.endswith(b"\n"):
        raise FrameError("frame is not one bounded line")
    try:
        value = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_no_constant,
            parse_int=_integer_literal,
            parse_float=_float_literal,
        )
        json.dumps(value, ensure_ascii=False).encode("utf-8")  # A lone surrogate cannot be carried on.
    except FrameError:
        raise
    except (ValueError, RecursionError, OverflowError, TypeError) as error:  # JSON and Unicode errors included.
        raise FrameError(f"frame is not UTF-8 JSON: {error}") from error
    _plain(value)
    if not isinstance(value, dict):
        raise FrameError("frame is not an object")
    return cast(Frame, value)


def read_frame(stream: BinaryIO) -> Frame | None:
    """Read the next frame, or None at end of input; a line cut short or over the bound is an error."""
    line = stream.readline(MAX_FRAME_BYTES)
    if not line:
        return None
    if not line.endswith(b"\n"):
        raise FrameError("frame exceeds the bound" if len(line) == MAX_FRAME_BYTES else "input ended inside a frame")
    return decode(line)


Check = Callable[[object], bool]


def _pattern(expression: str, limit: int = 120) -> Check:
    compiled = re.compile(expression)
    return lambda value: isinstance(value, str) and len(value) <= limit and compiled.fullmatch(value) is not None


def _exactly(constant: object) -> Check:
    return lambda value: type(value) is type(constant) and value == constant


def _one_of(*choices: str | None) -> Check:
    return lambda value: (value is None or isinstance(value, str)) and value in choices


def _integer(low: int, high: int) -> Check:
    return lambda value: type(value) is int and low <= value <= high


def _utf8(value: object) -> bool:
    """A string UTF-8 can carry: no lone surrogate."""
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _string(limit: int) -> Check:
    return lambda value: _utf8(value) and len(cast(str, value)) <= limit


def _text(value: object) -> bool:
    return _utf8(value) and bool(cast(str, value).strip())


def _finite(value: object) -> bool:
    return isinstance(value, float) and math.isfinite(value)


def _seconds(value: object) -> bool:
    return isinstance(value, float) and math.isfinite(value) and value >= 0


def _path(value: object) -> bool:
    return isinstance(value, str) and len(value) < 4096 and os.path.isabs(value) and os.path.normpath(value) == value


_NAME = _pattern(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9_-]+)*")  # Never ".", "..", hidden or nested.
_SHA256 = _pattern(r"[0-9a-f]{64}")
_REVISION = _pattern(r"[0-9a-f]{40}")
_MODEL_ID = _pattern(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_GRANT = _pattern(r"voices-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_LANGUAGE = _pattern(r"[A-Z][a-z]{1,31}")
_REF = _pattern(r"ref-[0-9a-f]{64}\.wav")
_FACT_KEY = _pattern(r"[a-z][a-z0-9_]{0,63}")
_PACKAGE = _pattern(r"[A-Za-z0-9][A-Za-z0-9._-]*", 100)
_VERSION_TEXT = _pattern(r"\S{1,64}")
_ID = _integer(1, 2**53)
_RATE = _integer(8_000, 192_000)
_FACT_INTEGER = _integer(-(2**53), 2**53)


def _mapping(value: object) -> dict[object, object] | None:
    return cast(dict[object, object], value) if isinstance(value, dict) else None


def _fact(value: object) -> bool:
    if isinstance(value, str):
        return len(value) <= 256
    return value is None or isinstance(value, bool) or _FACT_INTEGER(value) or _finite(value)


def _facts(value: object) -> bool:
    facts = _mapping(value)
    return facts is not None and len(facts) <= 32 and all(_FACT_KEY(k) and _fact(v) for k, v in facts.items())


def _packages(value: object) -> bool:
    packages = _mapping(value)
    return (
        packages is not None
        and 0 < len(packages) <= 128
        and all(_PACKAGE(k) and _VERSION_TEXT(v) for k, v in packages.items())
    )


def _word(value: object) -> bool:
    word = _mapping(value)
    return (
        word is not None
        and word.keys() == {"text", "start", "end"}
        and _string(1000)(word["text"])
        and _finite(word["start"])
        and _finite(word["end"])
    )


def _words(value: object) -> bool:
    return isinstance(value, list) and all(_word(word) for word in cast(list[object], value))


_CALL = {"id": _ID, "call": _NAME}
_REQUESTS: dict[str, dict[str, Check]] = {
    "open": {"grant": _GRANT},
    "load": {
        "id": _ID,
        "role": _one_of(*ROLES),
        "model_id": _MODEL_ID,
        "revision": _REVISION,
        "snapshot": _path,
        "loop": _one_of(None, *LOOPS),
    },
    "design": {**_CALL, "text": _text, "instruct": _text, "language": _LANGUAGE},
    "clone": {
        **_CALL,
        "text": _text,
        "language": _LANGUAGE,
        "ref": _REF,
        "ref_sha256": _SHA256,
        "ref_text": _text,
        "ref_text_sha256": _SHA256,
    },
    "recognize": {**_CALL, "audio": _NAME, "audio_sha256": _SHA256, "language": _LANGUAGE},
    "align": {**_CALL, "audio": _NAME, "audio_sha256": _SHA256, "text": _text, "language": _LANGUAGE},
}
_AUDIO: dict[str, Check] = {
    "audio": _exactly(OUT_WAV),
    "sha256": _SHA256,
    "sample_rate": _RATE,
    "samples": _integer(1, MAX_AUDIO_BYTES // 4),
}
_RESULTS: dict[str, dict[str, Check]] = {
    "load": {},
    "design": _AUDIO,
    "clone": {**_AUDIO, "ref_sha256": _SHA256, "ref_text_sha256": _SHA256},
    "recognize": {"transcript": _utf8, "audio_sha256": _SHA256},
    "align": {"words": _words, "audio_sha256": _SHA256},
}
_ECHOES = ("ref_sha256", "ref_text_sha256", "audio_sha256")
_HELLO: dict[str, Check] = {
    "v": _exactly(VERSION),
    "event": _exactly("hello"),
    "pid": _integer(1, 2**31),
    "pgid": _integer(1, 2**31),
    "python": _pattern(r"\d+\.\d+\.\d+\S*", 32),
}
_READY: dict[str, Check] = {
    "event": _exactly("ready"),
    "executable": lambda value: isinstance(value, str) and len(value) < 4096 and os.path.isabs(value),
    "source_sha256": _SHA256,
    "packages": _packages,
    "cuda": lambda value: value is None or _VERSION_TEXT(value),
    "device": _string(256),
}
_FATAL: dict[str, Check] = {
    "event": _exactly("fatal"),
    "code": _one_of(*FATAL_EVENTS),
    "message": _string(MAX_MESSAGE_CHARS),
}
_REFUSAL: dict[str, Check] = {
    "ok": _exactly(False),
    "code": _one_of(*WORKER_REFUSALS, *ENGINE_REFUSALS, *FATAL_REPLIES),
    "message": _string(MAX_MESSAGE_CHARS),
}


def _object(frame: object, kind: str) -> Frame:
    """The frame as an object of string keys, or :class:`FrameError`."""
    if not isinstance(frame, dict) or not all(isinstance(key, str) for key in cast(dict[object, object], frame)):
        raise FrameError(f"{kind} is not an object of string keys")
    return cast(Frame, frame)


def _check(frame: Frame, fields: Mapping[str, Check], kind: str) -> Frame:
    frame = _object(frame, kind)
    if frame.keys() != fields.keys():
        raise FrameError(f"{kind} must have exactly {sorted(fields)}, not {sorted(frame)}")
    for key, valid in fields.items():
        if not valid(frame[key]):
            raise FrameError(f"{kind} has an invalid {key}")
    return frame


def check_request(frame: Frame) -> Frame:
    """Validate a request as the service sends it and as the worker receives it."""
    op = _object(frame, "request").get("op")
    if not isinstance(op, str) or op not in _REQUESTS:
        raise FrameError(f"unknown request {op!r}")
    _check(frame, {"op": _exactly(op), **_REQUESTS[op]}, f"{op} request")
    if op == "load":
        if os.path.basename(frame["snapshot"]) != frame["revision"]:
            raise FrameError("load snapshot must be the directory of its revision")
        if (frame["loop"] is None) != (frame["role"] in ("asr", "align")):
            raise FrameError("load names a loop for design and base, and only for them")
    if op == "clone" and (
        frame["ref"] != f"ref-{frame['ref_sha256']}.wav"
        or hashlib.sha256(frame["ref_text"].encode("utf-8")).hexdigest() != frame["ref_text_sha256"]
    ):
        raise FrameError("clone ref and ref_text must match their SHA-256")
    return frame


def check_hello(frame: Frame) -> Frame:
    """Validate the worker's first frame."""
    return _check(frame, _HELLO, "hello")


def check_fatal(frame: Frame) -> Frame:
    """Validate the event with which the worker ends without answering a request id."""
    return _check(frame, _FATAL, "fatal event")


def check_open_answer(frame: Frame, grant: str) -> Frame:
    """Validate the answer to ``open``: ``ready`` for that grant, or a ``fatal`` event."""
    if _object(frame, "open answer").get("event") == "fatal":
        return check_fatal(frame)
    return _check(frame, {**_READY, "grant": _exactly(grant)}, "ready event")


def check_reply(request: Frame, frame: Frame) -> Frame:
    """Validate the answer to one request: its result, a refusal, or a ``fatal`` event."""
    if _object(frame, "reply").get("event") == "fatal":
        return check_fatal(frame)
    answer = _exactly(request["id"])
    if frame.get("ok") is not True:
        return _check(frame, {"id": answer, **_REFUSAL}, "refusal")
    op = request["op"]
    fields: dict[str, Check] = {
        "id": answer,
        "ok": _exactly(True),
        **_RESULTS[op],
        "seconds": _seconds,
        "facts": _facts,
    }
    _check(frame, fields, f"{op} result")
    if any(frame[key] != request[key] for key in _ECHOES if key in fields):
        raise FrameError(f"{op} result does not echo the inputs it was sent")
    return frame


_WAV = struct.Struct("<4sI4s4sIHHIIHHH4sII4sI")
WAV_HEADER_BYTES = _WAV.size


def float_wav_header(samples: int, sample_rate: int) -> bytes:
    """The one header the worker writes: mono IEEE float32 with a fact chunk, its data straight after."""
    size = samples * 4
    return _WAV.pack(
        b"RIFF", _WAV.size - 8 + size, b"WAVE", b"fmt ", 18, 3, 1, sample_rate, sample_rate * 4, 4, 32, 0,
        b"fact", 4, samples, b"data", size,
    )  # fmt: skip


def split_float_wav(data: bytes) -> tuple[int, bytes]:
    """Return the sample rate and samples of a WAV the worker wrote, refusing any other layout."""
    if len(data) <= _WAV.size:
        raise FrameError("WAV holds no samples")
    fields = _WAV.unpack_from(data)
    rate, samples = fields[7], fields[14]
    if not (_RATE(rate) and samples <= MAX_AUDIO_BYTES // 4 and len(data) == _WAV.size + samples * 4):
        raise FrameError("WAV is not the worker's mono float32 layout")
    if data[: _WAV.size] != float_wav_header(samples, rate):
        raise FrameError("WAV is not the worker's mono float32 layout")
    return rate, data[_WAV.size :]
