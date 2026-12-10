"""The service's side of the DGX Spark worker's frames (`voices.spark.custody.worker_pipe`), against a worker that
misbehaves on purpose (`fakes/rogue_worker.py`), started through the lane's own launch as the real worker is.

Whatever the worker does wrong, the exchange ends with `PipeEnded` and why, never with a reply; the pipe itself never
signals, waits for or reaps the worker, which the custodian alone ends. A fatal answer is an answer: the lane ends
that worker.
"""

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from custody_lane_rig import LaneRig
from worker_child import GRANT

from voices.spark.custody import worker_pipe
from voices.spark.custody.worker_pipe import PipeEnded
from voices.spark.worker_root import worker_environment

LOAD = {"op": "load", "role": "asr", "model_id": "Qwen/Qwen3-ASR-1.7B-hf", "revision": "a" * 40, "loop": None}
ADDED_BY_THE_SYSTEM = {"__CF_USER_TEXT_ENCODING"} if sys.platform == "darwin" else set()


def load(root: Path) -> dict[str, Any]:
    return {**LOAD, "snapshot": str(root.parent / "hub" / LOAD["revision"])}


def requests_seen(root: Path) -> list[dict[str, Any]]:
    log = root / "rogue-requests.log"
    return [json.loads(line) for line in log.read_bytes().splitlines()] if log.exists() else []


def test_a_worker_starts_with_the_standard_descriptors_its_cgroups_procs_and_the_lock_alone(rogue, rogue_rig: LaneRig):
    pipe = rogue({})
    pipe.hello(10)
    start = json.loads((rogue_rig.root / "rogue-start.json").read_text())
    engines, procs, cgroup = start["argv"]
    assert engines == str(rogue_rig.plan_path) and cgroup.startswith(rogue_rig.tree.kernel.path("worker-voices-"))
    lock = os.fstat(rogue_rig.lock.fileno())
    assert [fd for fd, *_ in start["fds"]] == sorted({0, 1, 2, rogue_rig.lock.fileno(), int(procs)})
    assert [entry[1:3] for entry in start["fds"] if entry[0] == rogue_rig.lock.fileno()] == [[lock.st_dev, lock.st_ino]]
    environ = {key: value for key, value in start["environ"].items() if key not in ADDED_BY_THE_SYSTEM}
    assert environ == worker_environment(rogue_rig.root)
    assert (start["pid"], start["pgid"], start["ppid"]) == (pipe.pid, pipe.pid, os.getpid())


@pytest.mark.parametrize(
    ("hello", "reason"),
    [
        ("wrong_pid", "introduced itself as another process or group than the one Voices started"),
        ("wrong_pgid", "introduced itself as another process or group than the one Voices started"),
        ("noise_first", "sent something that is not a valid answer"),
        ("silent", "did not answer within 0.5 s"),
        (2, "closed its connection"),
    ],
)
def test_a_worker_is_believed_only_after_a_valid_hello_from_itself(rogue, hello, reason):
    pipe = rogue({"hello": hello})
    with pytest.raises(PipeEnded) as ended:
        pipe.hello(0.5 if hello == "silent" else 10)
    assert reason in ended.value.reason
    assert ended.value.overdue is (hello == "silent")
    assert pipe.introduced is None


def test_a_second_hello_is_a_worker_speaking_out_of_turn(rogue):
    pipe = rogue({"hello": "twice"})
    pipe.hello(10)
    with pytest.raises(PipeEnded) as ended:
        pipe.open(GRANT, 10)
    assert ended.value.reason == "spoke when nothing was asked of it"


def test_a_ready_for_another_grant_is_not_an_answer(rogue):
    pipe = rogue({"ready": "wrong_grant"})
    pipe.hello(10)
    with pytest.raises(PipeEnded) as ended:
        pipe.open(GRANT, 10)
    assert "sent something that is not a valid answer" in ended.value.reason


@pytest.mark.parametrize(
    ("behaviour", "reason"),
    [
        ("wrong_id", "answered a request it was not asked"),
        ("twice", "sent more than one answer"),
        ("noise_first", "sent something that is not a valid answer"),
        ("huge", "sent a message longer than the protocol allows"),
        ("close_stdout", "closed its connection"),
        ("silent", "did not answer within 1 s"),
        ("cut", "closed its connection"),
        (6, "closed its connection"),
    ],
)
def test_every_bad_answer_ends_the_exchange_and_is_never_a_reply(rogue, rogue_rig: LaneRig, behaviour, reason):
    pipe = rogue({"replies": [behaviour]})
    pipe.hello(10)
    pipe.open(GRANT, 10)
    with pytest.raises(PipeEnded) as ended:
        pipe.request(load(rogue_rig.root), 1 if behaviour == "silent" else 10)
    assert reason in ended.value.reason
    assert ended.value.overdue is (behaviour == "silent")


@pytest.mark.parametrize("behaviour", ["fatal_stay", "fatal_event"])
def test_a_fatal_answer_is_the_answer_and_says_the_worker_ends(rogue, rogue_rig: LaneRig, behaviour):
    pipe = rogue({"replies": [behaviour]})
    pipe.hello(10)
    pipe.open(GRANT, 10)
    answer = pipe.request(load(rogue_rig.root), 10)
    assert worker_pipe.fatal(answer)


def test_output_while_nothing_was_asked_ends_the_next_exchange_before_its_request_is_sent(rogue, rogue_rig: LaneRig):
    pipe = rogue({"replies": ["stray_later"]})
    pipe.hello(10)
    pipe.open(GRANT, 10)
    assert pipe.request(load(rogue_rig.root), 10) == {"id": 1, "ok": True, "seconds": 0.0, "facts": {}}
    deadline = time.monotonic() + 10
    while not (rogue_rig.root / "rogue-stray.done").exists():
        assert time.monotonic() < deadline, "the rogue never spoke out of turn"
        time.sleep(0.02)
    with pytest.raises(PipeEnded) as ended:
        pipe.request(load(rogue_rig.root), 10)
    assert ended.value.reason == "spoke when nothing was asked of it"
    assert [request["id"] for request in requests_seen(rogue_rig.root)] == [1]
