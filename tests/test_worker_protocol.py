"""Worker protocol v1 as both sides apply it: bounded strict frames, exact request and reply shapes, the WAV layout,
and worker files that import nothing but the standard library."""

import ast
import importlib.util
import io
import json
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from worker_child import FAKE_ENGINES, GRANT, WORKER_DIR, clone, design, float32, recognize, sha256

from voices.catalog import SPARK
from voices.domain.contracts import SUPPORTED_LANGUAGE_LABELS
from voices.spark_worker import protocol
from voices.spark_worker.protocol import FrameError


def _load_frame(role: str = "design", **changes: Any) -> dict[str, Any]:
    pin = SPARK.pins[role]
    frame = {
        "op": "load",
        "id": 1,
        "role": role,
        "model_id": pin.model_id,
        "revision": pin.revision,
        "snapshot": f"/hub/snapshots/{pin.revision}",
        "loop": "faster" if role in ("design", "base") else None,
    }
    return {**frame, **changes}


def test_frames_round_trip_as_one_line_each():
    frame = {"op": "design", "text": "Ciao, 世界 \u2028 done", "id": 3}
    line = protocol.encode(frame)
    assert line.count(b"\n") == 1 and line.endswith(b"\n")
    assert protocol.decode(line) == frame
    stream = io.BytesIO(line + protocol.encode({"op": "x"}))
    assert [protocol.read_frame(stream), protocol.read_frame(stream), protocol.read_frame(stream)] == [
        frame,
        {"op": "x"},
        None,
    ]


@pytest.mark.parametrize(
    "line",
    [
        b'{"a": 1}',  # No newline.
        b'{"a": NaN}\n',
        b'{"a": -Infinity}\n',
        b'{"a": 1, "a": 2}\n',
        b"[1, 2]\n",
        b'"text"\n',
        b'{"a": 1} {"b": 2}\n',
        b'{"a": "\\ud800"}\n',  # A lone surrogate cannot be carried on as UTF-8.
        b'{"a": "\xff"}\n',
        b"\n",
    ],
)
def test_a_line_that_is_not_one_strict_json_object_is_refused(line):
    with pytest.raises(FrameError):
        protocol.decode(line)


def test_frames_are_bounded_in_both_directions():
    room = protocol.MAX_FRAME_BYTES - len(protocol.encode({"t": ""}))
    assert len(protocol.encode({"t": "x" * room})) == protocol.MAX_FRAME_BYTES
    with pytest.raises(protocol.FrameTooLarge):
        protocol.encode({"t": "x" * (room + 1)})
    long_line = json.dumps({"t": "x" * (room + 1)}).encode() + b"\n"
    with pytest.raises(FrameError, match="exceeds the bound"):
        protocol.read_frame(io.BytesIO(long_line))
    with pytest.raises(FrameError, match="inside a frame"):
        protocol.read_frame(io.BytesIO(b'{"op": "open"'))
    for value in (float("nan"), {1, 2}, "\udc80"):
        with pytest.raises(FrameError):
            protocol.encode({"value": value})


@pytest.mark.parametrize(
    "frame",
    [
        {"op": "open", "grant": GRANT},
        *(_load_frame(role) for role in SPARK.pins),
        design(1, "job-1.2.attempt_3"),
        clone(1, "c", b"reference"),
        recognize(1, "c", b"\0" * 8),
        {**recognize(1, "c", b"\0" * 8), "op": "align", "text": "one two"},
    ],
)
def test_each_request_the_service_sends_is_valid(frame):
    assert protocol.check_request(frame) is frame


@pytest.mark.parametrize(
    "frame",
    [
        {"op": "open", "grant": "voices-not-a-uuid"},
        {"op": "open", "grant": GRANT, "id": 1},
        {"op": "unload", "id": 1},
        {"grant": GRANT},
        _load_frame(id=True),
        _load_frame(id=1.0),
        _load_frame(id=0),
        _load_frame(id=2**53 + 1),
        {**_load_frame(), "role": "vocoder"},
        _load_frame(model_id="no-slash"),
        _load_frame(revision="A" * 40),
        _load_frame(snapshot="hub/snapshots/" + SPARK.pins["design"].revision),
        _load_frame(snapshot=f"/hub/x/../snapshots/{SPARK.pins['design'].revision}"),
        _load_frame(snapshot="/hub/snapshots/" + "0" * 40),
        _load_frame(loop=None),
        _load_frame(loop="compile"),
        _load_frame("asr", loop="stock"),
        {**design(1, "c"), "language": "english"},
        {**design(1, "c"), "text": "   "},
        {**design(1, "c"), "extra": 1},
        {key: value for key, value in design(1, "c").items() if key != "instruct"},
        {**design(1, "c"), "call": "A"},
        {**design(1, "c"), "call": "a."},
        {**design(1, "c"), "call": "x" * 121},
        {**clone(1, "c", b"reference"), "ref": f"ref-{sha256(b'other')}.wav"},
        {**clone(1, "c", b"reference"), "ref_text": "Other words."},
        {**recognize(1, "c", b"\0" * 8), "audio_sha256": "F" * 64},
    ],
)
def test_a_request_off_its_exact_shape_is_refused(frame):
    with pytest.raises(FrameError):
        protocol.check_request(frame)


def test_every_language_the_product_offers_passes_the_worker():
    for label in SUPPORTED_LANGUAGE_LABELS:
        protocol.check_request({**design(1, "c"), "language": label})


def _audio_reply(request: dict[str, Any], **changes: Any) -> dict[str, Any]:
    reply = {"id": request["id"], "ok": True, "audio": "out.wav", "sha256": "a" * 64, "sample_rate": 24_000}
    reply |= {"samples": 2400, "seconds": 1.5, "facts": {"loop": "faster", "top_k": 50, "temperature": 0.9}}
    if request["op"] == "clone":
        reply |= {"ref_sha256": request["ref_sha256"], "ref_text_sha256": request["ref_text_sha256"]}
    return {**reply, **changes}


def test_replies_carry_exactly_their_result_or_a_known_code():
    speak, copy, hear = design(4, "c"), clone(5, "c", b"reference"), recognize(6, "c", b"\0" * 8)
    align = {**hear, "op": "align", "text": "one"}
    heard = {"id": 6, "ok": True, "audio_sha256": hear["audio_sha256"], "seconds": 0.0, "facts": {}}
    words = [{"text": "one", "start": 0.0, "end": 0.25}]
    valid = [
        (speak, _audio_reply(speak)),
        (copy, _audio_reply(copy)),
        (hear, {**heard, "transcript": ""}),
        (align, {**heard, "words": words}),
        (_load_frame(), {"id": 1, "ok": True, "seconds": 2.0, "facts": {}}),
        (speak, {"id": 4, "ok": False, "code": "cuda_fatal", "message": "lost"}),
        (hear, {"id": 6, "ok": False, "code": "input_unusable", "message": "changed"}),
        (speak, {"event": "fatal", "code": "bad_frame", "message": "no"}),
    ]
    for request, reply in valid:
        assert protocol.check_reply(request, reply) is reply


@pytest.mark.parametrize(
    "changes",
    [
        {"id": 5},
        {"id": True},
        {"audio": "../out.wav"},
        {"audio": "/tmp/out.wav"},
        {"samples": 0},
        {"sample_rate": 1000},
        {"seconds": -1.0},
        {"seconds": 1},
        {"facts": {"nested": [1]}},
        {"facts": {"Bad-Key": 1}},
        {"facts": {f"k{index}": index for index in range(33)}},
        {"facts": {"long": "x" * 257}},
        {"extra": 1},
        {"ok": 1},
    ],
)
def test_a_reply_off_its_exact_shape_is_refused(changes):
    request = design(4, "c")
    with pytest.raises(FrameError):
        protocol.check_reply(request, _audio_reply(request, **changes))


@pytest.mark.parametrize(
    ("request_frame", "reply"),
    [
        (clone(5, "c", b"reference"), {"ref_sha256": sha256(b"other")}),
        (recognize(6, "c", b"\0" * 8), {"audio_sha256": sha256(b"other")}),
    ],
)
def test_a_result_must_echo_the_inputs_it_was_sent(request_frame, reply):
    base = (
        _audio_reply(request_frame)
        if request_frame["op"] == "clone"
        else {
            "id": 6,
            "ok": True,
            "transcript": "t",
            "audio_sha256": request_frame["audio_sha256"],
            "seconds": 0.0,
            "facts": {},
        }
    )
    with pytest.raises(FrameError, match="echo"):
        protocol.check_reply(request_frame, {**base, **reply})


@pytest.mark.parametrize(
    "reply",
    [
        {"id": 4, "ok": False, "code": "oops", "message": "?"},
        {"id": 4, "ok": False, "code": "bad_frame", "message": "?"},
        {"id": 4, "ok": False, "code": "cuda_fatal"},
        {"id": 4, "ok": False, "code": "cuda_fatal", "message": "x" * (protocol.MAX_MESSAGE_CHARS + 1)},
        {"event": "fatal", "code": "cuda_fatal", "message": "events have their own codes"},
        {"id": 4, "ok": True, "words": [{"text": "a", "start": 0, "end": 1.0}], "audio_sha256": "a" * 64},
    ],
)
def test_a_refusal_or_event_off_its_shape_is_refused(reply):
    with pytest.raises(FrameError):
        protocol.check_reply(design(4, "c"), reply)


def test_hello_and_ready_are_exact():
    hello = {"v": 1, "event": "hello", "pid": 10, "pgid": 10, "python": "3.14.9"}
    assert protocol.check_hello(hello)
    for wrong in ({"v": True}, {"v": 2}, {"pid": 0}, {"python": "three"}, {"extra": 1}):
        with pytest.raises(FrameError):
            protocol.check_hello({**hello, **wrong})
    ready = {"event": "ready", "grant": GRANT, "executable": "/engine/bin/python", "source_sha256": "a" * 64}
    ready |= {"packages": {"torch": "2.15.0+cu132"}, "cuda": "13.2", "device": "NVIDIA GB10"}
    assert protocol.check_open_answer(ready, GRANT)
    assert protocol.check_open_answer({**ready, "cuda": None}, GRANT)
    for wrong in ({"grant": GRANT.replace("0f1e", "0f1f")}, {"packages": {}}, {"executable": "python"}, {"x": 1}):
        with pytest.raises(FrameError):
            protocol.check_open_answer({**ready, **wrong}, GRANT)
    fatal = {"event": "fatal", "code": "engine_unavailable", "message": "no torch"}
    assert protocol.check_open_answer(fatal, GRANT) is fatal


def test_the_worker_wav_is_mono_float32_that_other_readers_accept():
    samples = float32(2400)
    wav = protocol.float_wav_header(2400, 24_000) + samples
    assert len(wav) == protocol.WAV_HEADER_BYTES + len(samples)
    assert protocol.split_float_wav(wav) == (24_000, samples)
    header = struct.unpack("<4sI4s4sIHHIIHHH4sII4sI", wav[: protocol.WAV_HEADER_BYTES])
    expected = (
        b"RIFF", 50 + len(samples), b"WAVE", b"fmt ", 18, 3, 1, 24_000, 96_000, 4, 32, 0,
        b"fact", 4, 2400, b"data", len(samples),
    )  # fmt: skip
    assert header == expected
    assert wav[protocol.WAV_HEADER_BYTES :] == samples
    if importlib.util.find_spec("scipy") is not None:
        from scipy.io import wavfile

        rate, array = wavfile.read(io.BytesIO(wav))
        assert (rate, array.dtype.str, array.shape) == (24_000, "<f4", (2400,))
        assert array.tobytes() == samples
    for broken in (
        wav[:-1],
        wav + b"\0",
        wav[: protocol.WAV_HEADER_BYTES],
        protocol.float_wav_header(1, 1000) + b"\0" * 4,
    ):
        with pytest.raises(FrameError):
            protocol.split_float_wav(broken)
    pcm = bytearray(wav)
    pcm[20] = 1  # PCM instead of IEEE float.
    with pytest.raises(FrameError):
        protocol.split_float_wav(bytes(pcm))


class _Coded(Exception):
    def __init__(self, code: object) -> None:
        super().__init__("coded")
        self.code = code


def test_engine_codes_and_messages():
    assert protocol.engine_code(_Coded("output_refused")) == "output_refused"
    assert protocol.engine_code(_Coded("cuda_fatal")) == "cuda_fatal"
    for code in ("not_loaded", "bad_frame", ["cuda_fatal"], None):
        assert protocol.engine_code(_Coded(code)) is None
    assert protocol.engine_code(ValueError("plain")) is None
    assert protocol.message("bad \udc80 byte") == "bad \\udc80 byte"
    assert len(protocol.message("x" * 5000)) == protocol.MAX_MESSAGE_CHARS


def _imports(path: Path) -> tuple[set[str], set[str]]:
    """Top-level modules a file imports when it runs, and those it imports only for type checkers."""
    tree = ast.parse(path.read_text())
    typing_only: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            typing_only |= {id(child) for statement in node.body for child in ast.walk(statement)}
    running, checking = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = {alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names = {"." * node.level + (node.module or "").partition(".")[0]}
        else:
            continue
        (checking if id(node) in typing_only else running).update(names)
    return running, checking


@pytest.mark.parametrize("path", [*sorted(WORKER_DIR.glob("*.py")), FAKE_ENGINES], ids=lambda path: path.name)
def test_worker_files_import_only_the_standard_library_when_they_run(path):
    running, checking = _imports(path)
    assert running <= set(sys.stdlib_module_names), running
    assert checking <= {"."}, checking  # main.py names its sibling protocol for type checkers only.


def test_importing_the_worker_package_moves_no_descriptor_and_runs_nothing():
    script = "import voices.spark_worker.main, voices.spark_worker.engines; print('stdout is still stdout')"
    result = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, check=False)
    assert (result.returncode, result.stdout, result.stderr) == (0, "stdout is still stdout\n", "")
