"""The DGX Spark worker as a real child process: barrier, opening, one request at a time, stdout hygiene, exits.

Every case starts `src/voices/spark_worker/main.py` with `-I -B -S` on the interpreter running the tests, in its own
process group, through the stand-in for the kernel records its confinement reads (`worker_launch.py`), and drives it
with the fake engines; no Torch, CUDA, model or audio device is involved.
"""

import hashlib
import os
import platform
import signal
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import pytest
from worker_child import (
    CGROUP,
    FAKE_ENGINES,
    GRANT,
    SHIPPED_ENGINES,
    WORKER,
    call_dir,
    clone,
    design,
    engine_log,
    float32,
    load,
    recognize,
    sha256,
)

from voices.spark_worker import protocol

STDLIB_DIR = Path(sysconfig.get_path("stdlib")).resolve()


def test_the_worker_says_hello_from_its_own_group_and_leaves_at_end_of_input_without_its_engine(spawn, worker_root):
    child = spawn(plan={"noisy": True})
    hello = protocol.check_hello(child.frame())
    assert hello["pid"] == hello["pgid"] == child.process.pid
    assert child.procs.read_text() == str(child.process.pid)  # It placed itself before it said anything.
    assert hello["python"] == platform.python_version()
    time.sleep(0.2)  # Blocked at the barrier: still nothing has read the engines module.
    assert child.process.poll() is None
    assert engine_log(worker_root) == []
    child.close_input()
    assert child.finish() == 0
    assert engine_log(worker_root) == []
    assert "fake engine" not in child.stderr()


def test_the_engine_module_runs_only_after_open_and_finds_only_the_standard_library_imported(spawn, worker_root):
    child = spawn()
    ready = child.open()
    events = engine_log(worker_root)
    assert [event["event"] for event in events] == ["imported", "opened"]
    origins = events[0]["origins"]  # Every module imported that the interpreter does not list as its own.
    ours = {
        "__main__": str(WORKER),
        "spark_worker_protocol": str(WORKER.parent / "protocol.py"),
        "spark_worker_confine": str(WORKER.parent / "confine.py"),
        "spark_worker_engines": str(FAKE_ENGINES),
    }
    assert {name: origins.pop(name) for name in ours} == ours
    assert all(Path(origin).resolve().is_relative_to(STDLIB_DIR) for origin in origins.values()), origins
    assert not {"voices", "numpy", "torch"} & set(events[0]["modules"])
    assert ready["executable"] == sys.executable
    assert (ready["packages"], ready["cuda"], ready["device"]) == ({"fake-torch": "0.0"}, "fake", "fake device")
    executed = b"".join(path.read_bytes() for path in (WORKER, WORKER.with_name("protocol.py"), WORKER.with_name(
        "confine.py"), FAKE_ENGINES))  # fmt: skip
    assert ready["source_sha256"] == hashlib.sha256(executed).hexdigest()
    child.close_input()
    assert child.finish() == 0


def test_nothing_an_engine_prints_reaches_the_frame_stream(spawn, worker_root, tmp_path):
    child = spawn(plan={"noisy": True})
    child.open()
    call_dir(worker_root, "speak")
    call_dir(worker_root, "hear")
    audio = float32(1600)
    (worker_root / "calls" / "hear" / "input.f32").write_bytes(audio)
    for request in (load(1, tmp_path, "design"), design(2, "speak"), load(3, tmp_path, "asr")):
        assert child.ask(request)["ok"] is True
    assert child.ask(recognize(4, "hear", audio))["transcript"] == "Fake words from 1600."
    child.close_input()
    assert child.finish() == 0  # Every stdout line was a frame; finish() requires nothing after the last one.
    stderr = child.stderr()
    for where in ("import", "open", "load", "design", "recognize"):
        assert f"fake engine noise at {where}" in stderr
        assert f"{{not a frame from {where}}}" in stderr
        assert f"fake engine fd 1 noise at {where}" in stderr


def test_each_call_writes_or_reads_only_its_named_files_and_echoes_what_it_consumed(spawn, worker_root, tmp_path):
    child = spawn()
    child.open()
    for index, role in enumerate(("design", "base", "asr", "align"), start=1):
        assert child.ask(load(index, tmp_path, role))["facts"] == {"loop": "faster" if index < 3 else None}
    speak = call_dir(worker_root, "speak")
    reply = child.ask(design(10, "speak"))
    wav = (speak / "out.wav").read_bytes()
    assert (reply["audio"], reply["sha256"], reply["sample_rate"], reply["samples"]) == (
        "out.wav",
        sha256(wav),
        24_000,
        2400,
    )
    assert protocol.split_float_wav(wav) == (24_000, float32(2400))
    assert sorted(os.listdir(speak)) == ["out.wav"]

    reference = b"RIFF fake reference bytes"
    (worker_root / "refs" / f"ref-{sha256(reference)}.wav").write_bytes(reference)
    call_dir(worker_root, "copy")
    request = clone(11, "copy", reference)
    reply = child.ask(request)
    assert (reply["ref_sha256"], reply["ref_text_sha256"]) == (request["ref_sha256"], request["ref_text_sha256"])
    assert reply["facts"]["ref_read_sha256"] == sha256(reference)  # The engine received the verified bytes.
    assert engine_log(worker_root)[-1]["ref_len"] == len(reference)

    hear = call_dir(worker_root, "hear")
    audio = float32(16_000)
    (hear / "input.f32").write_bytes(audio)
    reply = child.ask(recognize(12, "hear", audio))
    assert (reply["transcript"], reply["audio_sha256"], reply["facts"]) == (
        "Fake words from 16000.",
        sha256(audio),
        {"new_tokens": 4},
    )
    align = {**recognize(13, "hear", audio), "op": "align", "text": "one two three four"}
    reply = child.ask(align)
    assert [word["text"] for word in reply["words"]] == ["one", "two", "three", "four"]
    assert (reply["words"][0]["start"], reply["words"][-1]["end"]) == (0.0, 1.0)
    assert sorted(os.listdir(hear)) == ["input.f32"]
    child.close_input()
    assert child.finish() == 0


def test_requests_are_answered_one_at_a_time_in_the_order_sent(spawn, worker_root, tmp_path):
    child = spawn()
    child.open()
    for call in ("a", "b", "c"):
        call_dir(worker_root, call)
    requests = [load(1, tmp_path, "design"), design(2, "a"), design(5, "b"), design(9, "c")]
    child.send(*requests)  # All four sit in the pipe before the first is answered.
    replies = [protocol.check_reply(request, child.frame()) for request in requests]
    assert [reply["id"] for reply in replies] == [1, 2, 5, 9]
    assert [event["event"] for event in engine_log(worker_root)][2:] == ["load", "design", "design", "design"]
    child.send(design(9, "a"))
    fatal = protocol.check_fatal(child.frame())
    assert fatal["code"] == "bad_frame" and "id above the last" in fatal["message"]
    assert child.finish() == protocol.EXIT_BAD_FRAME


def test_a_call_needs_its_role_loaded_once_from_a_snapshot_with_a_config(spawn, worker_root, tmp_path):
    child = spawn()
    child.open()
    call_dir(worker_root, "early")
    assert child.ask(design(1, "early"))["code"] == "not_loaded"
    missing = {
        **load(2, tmp_path, "align"),
        "snapshot": str(tmp_path / "nowhere" / load(2, tmp_path, "align")["revision"]),
    }
    assert child.ask(missing)["code"] == "snapshot_unusable"
    assert child.ask(load(3, tmp_path, "design"))["ok"] is True
    assert child.ask(load(4, tmp_path, "design"))["code"] == "already_loaded"
    assert child.ask(design(5, "early"))["ok"] is True
    assert [event["event"] for event in engine_log(worker_root)][2:] == ["load", "design"]
    child.close_input()
    assert child.finish() == 0


def test_cuda_fatal_is_answered_and_then_ends_the_worker(spawn, worker_root, tmp_path):
    child = spawn(plan={"faults": {"design": {"raise": "cuda_fatal"}}})
    child.open()
    speak = call_dir(worker_root, "speak")
    child.ask(load(1, tmp_path, "design"))
    reply = child.ask(design(2, "speak"))
    assert (reply["ok"], reply["code"]) == (False, "cuda_fatal")
    assert child.finish() == protocol.EXIT_CUDA_FATAL
    assert os.listdir(speak) == []


def test_an_engine_refusal_keeps_the_worker_and_an_error_without_a_code_ends_it(spawn, worker_root, tmp_path):
    child = spawn(plan={"faults": {"design": {"raise": "output_refused"}, "recognize": {"raise": "unexpected"}}})
    child.open()
    for call in ("speak", "hear"):
        call_dir(worker_root, call)
    audio = float32(160)
    (worker_root / "calls" / "hear" / "input.f32").write_bytes(audio)
    child.ask(load(1, tmp_path, "design"))
    child.ask(load(2, tmp_path, "asr"))
    assert child.ask(design(3, "speak"))["code"] == "output_refused"
    assert os.listdir(worker_root / "calls" / "speak") == []
    reply = child.ask(recognize(4, "hear", audio))
    assert reply["code"] == "engine_failed" and "ValueError" in reply["message"]
    assert child.finish() == protocol.EXIT_ENGINE_FAILED
    assert "ValueError: fake engine failed without a code" in child.stderr()


@pytest.mark.parametrize("output", ["nan_facts", "empty_samples", "odd_samples", "bad_rate", "wrong_shape"])
def test_engine_output_the_protocol_cannot_carry_ends_the_worker_and_leaves_no_wav(
    spawn, worker_root, tmp_path, output
):
    child = spawn(plan={"faults": {"design": {"output": output}}})
    child.open()
    speak = call_dir(worker_root, "speak")
    child.ask(load(1, tmp_path, "design"))
    assert child.ask(design(2, "speak"))["code"] == "engine_failed"
    assert child.finish() == protocol.EXIT_ENGINE_FAILED
    assert os.listdir(speak) == []


def test_a_result_over_the_frame_bound_is_refused_and_the_worker_keeps_serving(spawn, worker_root, tmp_path):
    child = spawn(plan={"faults": {"recognize": {"output": "huge_transcript"}}})
    child.open()
    audio = float32(160)
    (call_dir(worker_root, "hear") / "input.f32").write_bytes(audio)
    child.ask(load(1, tmp_path, "asr"))
    assert child.ask(recognize(2, "hear", audio))["code"] == "result_too_large"
    child.ask(load(3, tmp_path, "align"))
    child.close_input()
    assert child.finish() == 0


def test_a_worker_that_dies_mid_call_leaves_no_reply(spawn, worker_root, tmp_path):
    child = spawn(plan={"faults": {"design": {"exit": 9}}})
    child.open()
    call_dir(worker_root, "speak")
    child.ask(load(1, tmp_path, "design"))
    child.send(design(2, "speak"))
    assert child.finish() == 9


def test_sigterm_ends_the_worker_at_its_barrier_and_inside_a_call(spawn, worker_root, tmp_path):
    waiting = spawn()
    protocol.check_hello(waiting.frame())
    os.killpg(waiting.process.pid, signal.SIGTERM)
    assert waiting.wait() == -signal.SIGTERM
    calling = spawn(plan={"faults": {"design": {"sleep": 60}}})
    calling.open()
    call_dir(worker_root, "speak")
    calling.ask(load(1, tmp_path, "design"))
    calling.send(design(2, "speak"))
    while not engine_log(worker_root) or engine_log(worker_root)[-1]["event"] != "design":
        time.sleep(0.02)
    started = time.monotonic()
    os.killpg(calling.process.pid, signal.SIGTERM)
    assert calling.wait() == -signal.SIGTERM
    assert time.monotonic() - started < 5


def test_the_shipped_engines_module_without_torch_refuses_to_open(spawn):
    child = spawn(engines=SHIPPED_ENGINES)
    protocol.check_hello(child.frame())
    child.send({"op": "open", "grant": GRANT})
    fatal = protocol.check_open_answer(child.frame(), GRANT)
    assert (fatal["event"], fatal["code"]) == ("fatal", "engine_unavailable")
    assert fatal["message"] == "ModuleNotFoundError: No module named 'torch'"  # This Mac has no Torch.
    assert child.finish() == protocol.EXIT_ENGINE_UNAVAILABLE


@pytest.mark.parametrize(
    ("flags", "arguments"),
    [
        (("-B", "-S"), None),
        (("-I", "-S"), None),
        (("-I", "-B"), None),
        (("-I", "-B", "-S"), ["fake_engines.py", "{fd}", CGROUP]),
        (("-I", "-B", "-S"), []),
        (("-I", "-B", "-S"), [str(FAKE_ENGINES), "{fd}"]),
        (("-I", "-B", "-S"), [str(FAKE_ENGINES), "procs", CGROUP]),
        (("-I", "-B", "-S"), [str(FAKE_ENGINES), "{fd}", CGROUP.lstrip("/")]),
    ],
    ids=["not-isolated", "writes-bytecode", "runs-site", "relative-engines", "no-engines", "no-cgroup", "no-descriptor",
         "relative-cgroup"],
)  # fmt: skip
def test_a_worker_started_outside_its_contract_exits_before_hello(spawn, flags, arguments):
    child = spawn(flags=flags, arguments=arguments)
    assert child.finish() == protocol.EXIT_USAGE
    assert "Voices Spark worker not started" in child.stderr()
    assert child.procs.read_text() == ""  # It never placed itself.


def test_a_worker_that_cannot_place_itself_exits_before_hello_and_before_its_engine(spawn, worker_root):
    child = spawn(procs_flags=os.O_RDONLY)  # Its cgroup's cgroup.procs refuses the write.
    assert child.finish() == protocol.EXIT_USAGE
    assert "it could not place and confine itself" in child.stderr()
    assert engine_log(worker_root) == []


def test_the_worker_refuses_to_run_where_the_kernel_cannot_show_it_confined(worker_root, tmp_path):
    procs = tmp_path / "cgroup.procs"
    procs.write_text("")
    fd = os.open(procs, os.O_WRONLY)
    try:  # No stand-in here: on this Mac there is no /proc to read; on Linux the test's own cgroup is not CGROUP.
        done = subprocess.run(
            [sys.executable, "-I", "-B", "-S", str(WORKER), str(FAKE_ENGINES), str(fd), CGROUP], cwd=worker_root,
            stdin=subprocess.DEVNULL, capture_output=True, pass_fds=(fd,), env={}, timeout=20, check=False,
        )  # fmt: skip
    finally:
        os.close(fd)
    assert (done.returncode, done.stdout) == (protocol.EXIT_USAGE, b"")
    assert b"it could not place and confine itself" in done.stderr
    assert engine_log(worker_root) == []


def test_a_worker_whose_root_others_can_enter_exits_before_hello(spawn, worker_root):
    worker_root.chmod(0o755)
    child = spawn()
    assert child.finish() == protocol.EXIT_USAGE
    assert "private" in child.stderr()


def test_clone_passes_verified_bytes_immune_to_post_read_file_replacement(worker_root):
    from voices.spark_worker import main as worker_main

    original = b"RIFF original verified wav bytes"
    ref_path = worker_root / "refs" / f"ref-{sha256(original)}.wav"
    ref_path.write_bytes(original)
    call_dir(worker_root, "swap")
    seen: list[object] = []

    class _StubEngine:
        def clone(self, *, text: str, language: str, ref: bytes, ref_text: str) -> tuple[bytes, int, dict[str, object]]:
            ref_path.write_bytes(b"TAMPERED AFTER VERIFICATION")
            seen.append(ref)
            return float32(160), 24_000, {}

    root_fd = os.open(worker_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        worker = worker_main.Worker(_StubEngine(), worker_main.Frames(-1), root_fd)  # type: ignore[arg-type]
        worker.loaded.add("base")
        reply = protocol.decode(worker.clone(clone(1, "swap", original)))
    finally:
        os.close(root_fd)
    assert reply["ok"] is True and reply["ref_sha256"] == sha256(original)
    assert seen == [original] and isinstance(seen[0], bytes)
