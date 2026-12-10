"""The worker reads and writes only inside the attempt folders it is named: `calls/<call>` and `refs`.

A name that could leave its folder never parses: the frame is refused and the worker ends before any file or engine
is touched. A link or a non-plain file where a folder, input or output belongs is refused for that request; the
worker keeps serving, the engine never runs, and what the link points at stays as it was.
"""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from worker_child import call_dir, clone, design, engine_log, float32, load, recognize, sha256

from voices.spark_worker import protocol

AUDIO = float32(1600)
REFERENCE = b"RIFF reference bytes"
OUTSIDE = "outside"


def _outside(tmp_path: Path) -> Path:
    """A folder beside the worker's root holding what a link could reach: a call folder, an input and a reference."""
    outside = tmp_path / OUTSIDE
    (outside / "speak").mkdir(parents=True)
    (outside / "input.f32").write_bytes(AUDIO)
    (outside / f"ref-{sha256(REFERENCE)}.wav").write_bytes(REFERENCE)
    (outside / "target.wav").write_bytes(b"keep me")
    return outside


def _snapshot_of(folder: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(folder)): path.read_bytes() if path.is_file() else None for path in folder.rglob("*")}


@pytest.mark.parametrize(
    "request_frame",
    [
        design(2, "../outside"),
        design(2, "speak/../../outside"),
        design(2, ".."),
        design(2, ".hidden"),
        design(2, ""),
        recognize(2, "speak", AUDIO, name="../input.f32"),
        recognize(2, "speak", AUDIO, name="/etc/passwd"),
        recognize(2, "speak", AUDIO, name="sub/input.f32"),
        {**clone(2, "speak", REFERENCE), "ref": f"../ref-{sha256(REFERENCE)}.wav"},
    ],
    ids=[
        "call-parent",
        "call-nested",
        "call-dotdot",
        "call-hidden",
        "call-empty",
        "input-parent",
        "input-absolute",
        "input-nested",
        "ref-parent",
    ],
)
def test_a_name_that_could_leave_its_folder_ends_the_worker_before_any_file_or_engine(
    spawn, worker_root, tmp_path, request_frame
):
    outside = _outside(tmp_path)
    before = _snapshot_of(outside)
    child = spawn()
    child.open()
    for index, role in enumerate(("design", "base", "asr"), start=1):
        assert child.ask({**load(index, tmp_path, role), "id": index})["ok"] is True
    child.send({**request_frame, "id": 9})
    fatal = protocol.check_fatal(child.frame())
    assert fatal["code"] == "bad_frame"
    assert child.finish() == protocol.EXIT_BAD_FRAME
    assert _snapshot_of(outside) == before
    assert [event["event"] for event in engine_log(worker_root)][2:] == ["load", "load", "load"]
    assert sorted(os.listdir(worker_root / "calls")) == []


Arrange = Callable[[Path, Path], None]


def _link_call(root: Path, outside: Path) -> None:
    (root / "calls" / "speak").symlink_to(outside / "speak")


def _link_calls(root: Path, outside: Path) -> None:
    (root / "calls").rmdir()
    (root / "calls").symlink_to(outside)


def _link_output(root: Path, outside: Path) -> None:
    (call_dir(root, "speak") / "out.wav").symlink_to(outside / "target.wav")


def _taken_output(root: Path, _outside: Path) -> None:
    (call_dir(root, "speak") / "out.wav").write_bytes(b"an earlier attempt")


def _no_call(_root: Path, _outside: Path) -> None:
    pass


def _link_input(root: Path, outside: Path) -> None:
    (call_dir(root, "speak") / "input.f32").symlink_to(outside / "input.f32")


def _fifo_input(root: Path, _outside: Path) -> None:
    os.mkfifo(call_dir(root, "speak") / "input.f32")


def _changed_input(root: Path, _outside: Path) -> None:
    (call_dir(root, "speak") / "input.f32").write_bytes(float32(1601)[:6400])


def _partial_sample_input(root: Path, _outside: Path) -> None:
    (call_dir(root, "speak") / "input.f32").write_bytes(AUDIO + b"\0")


def _link_refs(root: Path, outside: Path) -> None:
    call_dir(root, "speak")
    (root / "refs").rmdir()
    (root / "refs").symlink_to(outside)


def _link_reference(root: Path, outside: Path) -> None:
    call_dir(root, "speak")
    name = f"ref-{sha256(REFERENCE)}.wav"
    (root / "refs" / name).symlink_to(outside / name)


def _changed_reference(root: Path, _outside: Path) -> None:
    call_dir(root, "speak")
    (root / "refs" / f"ref-{sha256(REFERENCE)}.wav").write_bytes(REFERENCE + b"!")


CASES: dict[str, tuple[Arrange, dict[str, Any], str]] = {
    "call-folder-link": (_link_call, design(9, "speak"), "attempt_unusable"),
    "calls-folder-link": (_link_calls, design(9, "speak"), "attempt_unusable"),
    "call-folder-missing": (_no_call, design(9, "speak"), "attempt_unusable"),
    "output-link": (_link_output, design(9, "speak"), "attempt_unusable"),
    "output-taken": (_taken_output, design(9, "speak"), "attempt_unusable"),
    "input-link": (_link_input, recognize(9, "speak", AUDIO), "input_unusable"),
    "input-fifo": (_fifo_input, recognize(9, "speak", AUDIO), "input_unusable"),
    "input-changed": (_changed_input, recognize(9, "speak", AUDIO), "input_unusable"),
    "input-partial-sample": (_partial_sample_input, recognize(9, "speak", AUDIO + b"\0"), "input_unusable"),
    "refs-folder-link": (_link_refs, clone(9, "speak", REFERENCE), "input_unusable"),
    "reference-link": (_link_reference, clone(9, "speak", REFERENCE), "input_unusable"),
    "reference-changed": (_changed_reference, clone(9, "speak", REFERENCE), "input_unusable"),
}


@pytest.mark.parametrize("case", CASES, ids=list(CASES))
def test_a_link_or_unusable_file_is_refused_and_the_worker_keeps_serving(spawn, worker_root, tmp_path, case):
    arrange, request, code = CASES[case]
    outside = _outside(tmp_path)
    arrange(worker_root, outside)
    before = _snapshot_of(outside)
    child = spawn()
    child.open()
    for index, role in enumerate(("design", "base", "asr"), start=1):
        child.ask(load(index, tmp_path, role))
    reply = child.ask(request)
    assert (reply["ok"], reply["code"]) == (False, code)
    assert _snapshot_of(outside) == before
    assert [event["event"] for event in engine_log(worker_root)][2:] == ["load", "load", "load"]
    if case in ("output-link", "output-taken"):  # The name was taken before the call; the worker left it alone.
        assert (worker_root / "calls" / "speak" / "out.wav").is_symlink() == (case == "output-link")
    if (worker_root / "calls").is_symlink():  # Every call goes through `calls`; give the next one a real folder.
        (worker_root / "calls").unlink()
        (worker_root / "calls").mkdir(mode=0o700)
    fresh = call_dir(worker_root, "fresh")
    assert child.ask(design(10, "fresh"))["ok"] is True
    assert sorted(os.listdir(fresh)) == ["out.wav"]
    child.close_input()
    assert child.finish() == 0
