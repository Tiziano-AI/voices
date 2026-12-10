"""Every hostile frame, in either direction, is a `FrameError` and so retires the worker cleanly.

A frame that could make the parser itself fail (nesting past the interpreter's stack, an integer past its digit limit,
a number JSON reads as infinity, bytes that are not UTF-8) must not leak `RecursionError`, `ValueError`, `TypeError`
or `AttributeError` past the protocol: on the service's side such an exception would leave a live worker behind an
exchange that never ended it, and in the worker it would exit 1 without the `bad_frame` that says why.
"""

import json
import struct
from pathlib import Path
from typing import Any

import pytest
from worker_child import GRANT, load

from voices.domain.errors import WorkerGoneError
from voices.spark_worker import protocol

ROGUE = Path(__file__).parent / "fakes" / "rogue_worker.py"
DEEP_LIST = b'{"id":' + b"[" * 400_000 + b"]" * 400_000 + b"}\n"
HOSTILE_LINES = {
    "nesting past the stack": DEEP_LIST,
    "nesting just inside the line bound": b'{"facts":' + b'{"a":' * 150_000 + b"1" + b"}" * 150_000 + b"}\n",
    "integer past the digit limit": b'{"id":' + b"9" * 5000 + b"}\n",
    "integer of 21 digits": b'{"id":' + b"1" * 21 + b"}\n",
    "number read as infinity": b'{"id":1,"seconds":1e400}\n',
    "number read as minus infinity": b'{"seconds":-1e999}\n',
    "NaN": b'{"seconds":NaN}\n',
    "Infinity": b'{"seconds":Infinity}\n',
    "invalid UTF-8": b'{"a":"\xff\xfe"}\n',
    "lone surrogate": b'{"a":"\\ud800"}\n',
    "overlong UTF-8": b'{"a":"\xc0\xaf"}\n',
    "not an object": b"[1,2,3]\n",
    "a bare string": b'"open"\n',
    "two objects": b"{}{}\n",
    "duplicate key": b'{"a":1,"a":2}\n',
    "truncated": b'{"op":"open","grant":\n',
    "no newline": b'{"op":"open"}',
    "empty line": b"\n",
    "oversized": b'{"a":"' + b"x" * protocol.MAX_FRAME_BYTES + b'"}\n',
}


@pytest.mark.parametrize("line", HOSTILE_LINES.values(), ids=HOSTILE_LINES.keys())
def test_every_hostile_line_is_a_frame_error_and_nothing_else(line):
    with pytest.raises(protocol.FrameError):
        protocol.decode(line)


def deep(levels: int) -> dict[str, Any]:
    frame: dict[str, Any] = {"a": 1}
    for _ in range(levels):
        frame = {"a": frame}
    return frame


def circular() -> dict[str, Any]:
    frame: dict[str, Any] = {}
    frame["self"] = frame
    return frame


HOSTILE_FRAMES = {
    "nesting past the stack": deep(200_000),
    "nesting past the protocol": deep(20),
    "circular": circular(),
    "integer past the digit limit": {"a": 10**5000},
    "NaN": {"a": float("nan")},
    "infinity": {"a": float("inf")},
    "lone surrogate": {"a": "\ud800"},
    "bytes": {"a": b"bytes"},
    "a set": {"a": {1}},
    "a key that is not a string": {1: "one"},
    "a nested key that is not a string": {"facts": {None: 1}},
}


@pytest.mark.parametrize("frame", HOSTILE_FRAMES.values(), ids=HOSTILE_FRAMES.keys())
def test_every_frame_json_cannot_carry_exactly_is_refused_before_it_is_sent(frame):
    with pytest.raises(protocol.FrameError):
        protocol.encode(frame)


REQUEST = {"op": "load", "id": 1, "role": "asr", "model_id": "Qwen/Qwen3-ASR-1.7B-hf", "revision": "a" * 40,
           "snapshot": "/hub/" + "a" * 40, "loop": None}  # fmt: skip
SURROGATE_CLONE = {"op": "clone", "id": 1, "call": "c", "text": "Say.", "language": "English",
                   "ref": f"ref-{'a' * 64}.wav", "ref_sha256": "a" * 64, "ref_text": "\ud800",
                   "ref_text_sha256": "a" * 64}  # fmt: skip
WRONG_SHAPES: dict[str, tuple[Any, ...]] = {
    "request not an object": (protocol.check_request, [REQUEST]),
    "request with a key that is not a string": (protocol.check_request, {**REQUEST, 1: 2}),
    "request op not a string": (protocol.check_request, {**REQUEST, "op": ["load"]}),
    "request op unhashable": (protocol.check_request, {**REQUEST, "op": {"load": 1}}),
    "clone text with a lone surrogate": (protocol.check_request, SURROGATE_CLONE),
    "hello not an object": (protocol.check_hello, None),
    "hello with a key that is not a string": (protocol.check_hello, {"v": 1, 2: 3}),
    "fatal not an object": (protocol.check_fatal, "fatal"),
    "open answer not an object": (lambda frame: protocol.check_open_answer(frame, GRANT), 7),
    "open answer with an event that is not a string": (lambda f: protocol.check_open_answer(f, GRANT), {"event": []}),
    "reply not an object": (lambda frame: protocol.check_reply(REQUEST, frame), [1]),
    "reply with a key that is not a string": (lambda frame: protocol.check_reply(REQUEST, frame), {"id": 1, 0: 0}),
    "reply ok not a bool": (lambda frame: protocol.check_reply(REQUEST, frame), {"id": 1, "ok": [True]}),
    "reply with an event that is a dict": (lambda f: protocol.check_reply(REQUEST, f), {"event": {"a": 1}}),
}


@pytest.mark.parametrize(("check", "frame"), WRONG_SHAPES.values(), ids=WRONG_SHAPES.keys())
def test_a_frame_of_the_wrong_type_or_shape_is_a_frame_error(check, frame):
    with pytest.raises(protocol.FrameError):
        check(frame)


@pytest.mark.parametrize("samples", [0x3FFF_FFFF, 0xFFFF_FFFF, 0x4000_0000])
def test_a_wav_header_claiming_more_samples_than_a_wav_can_hold_is_a_frame_error(samples):
    data = bytearray(protocol.float_wav_header(1, 24_000) + b"\0\0\0\0")
    struct.pack_into("<I", data, 46, samples)  # The fact chunk's sample count.
    struct.pack_into("<I", data, 54, (samples * 4) & 0xFFFF_FFFF)  # The data chunk's size, as a writer would wrap it.
    with pytest.raises(protocol.FrameError):
        protocol.split_float_wav(bytes(data))


WORKER_LINES = {name: HOSTILE_LINES[name] for name in (
    "nesting past the stack", "integer past the digit limit", "number read as infinity", "invalid UTF-8",
    "not an object", "truncated",
)}  # fmt: skip


@pytest.fixture
def rogue(start_worker, worker_root):
    """Start `fakes/rogue_worker.py` as the service starts a worker, doing what ``plan`` says."""

    def start(plan: dict[str, Any], **options: Any):
        (worker_root / "rogue-worker.json").write_text(json.dumps(plan))
        return start_worker(main=ROGUE, **options)

    return start


@pytest.mark.parametrize("line", WORKER_LINES.values(), ids=WORKER_LINES.keys())
def test_a_worker_sent_a_hostile_line_says_bad_frame_and_exits_3(spawn, line):
    child = spawn()
    child.open()
    child.write(line)
    fatal = protocol.check_fatal(child.frame())
    assert fatal["code"] == "bad_frame"
    assert child.finish() == protocol.EXIT_BAD_FRAME
    assert "Traceback" not in child.stderr()


@pytest.mark.parametrize("line", WORKER_LINES.values(), ids=WORKER_LINES.keys())
def test_a_hostile_answer_ends_the_worker_on_the_services_side_as_a_broken_protocol(rogue, tmp_path, line):
    worker = rogue({"replies": [{"raw": line.hex()}]})
    worker.open(GRANT)
    with pytest.raises(WorkerGoneError) as gone:
        worker.request({key: value for key, value in load(1, tmp_path, "asr").items() if key != "id"}, 5)
    assert gone.value.ending == "broke_protocol"
    assert "sent something that is not a valid answer" in str(gone.value)
    assert worker.status is not None  # Reaped: nothing of it is left running.


def test_a_hostile_hello_ends_the_worker_before_spawn_returns(rogue):
    with pytest.raises(WorkerGoneError) as gone:
        rogue({"hello": {"raw": DEEP_LIST.hex()}})
    assert gone.value.ending == "broke_protocol" and gone.value.status is not None


def test_malformed_reply_request_and_oversized_int_encode_raise_frame_error():
    with pytest.raises(protocol.FrameError):
        protocol.check_reply({}, {})
    clone_reply = {
        "id": 1, "ok": True, "audio": "out.wav", "sha256": "a" * 64, "sample_rate": 24000,
        "samples": 1, "ref_sha256": "a" * 64, "ref_text_sha256": "b" * 64, "seconds": 0.1, "facts": {},
    }  # fmt: skip
    with pytest.raises(protocol.FrameError):
        protocol.check_reply({"op": "clone", "id": 1}, clone_reply)
    with pytest.raises(protocol.FrameError):
        protocol.encode({"id": 10**20})
    with pytest.raises(protocol.FrameError) as err:
        protocol.check_request({"op": {"secret": "x" * 100}})
    assert "secret" not in str(err.value)
