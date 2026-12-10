"""The service's side of the DGX Spark worker against a worker that misbehaves on purpose (`fakes/rogue_worker.py`).

The rogue starts exactly as the real worker does, so it also shows what a worker gets at exec. Whatever it does
wrong, the service ends and reaps it and raises how it ended: a misbehaving worker is never a reply.
"""

import json
import os
import select
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from worker_child import GRANT

from voices.domain.errors import WorkerGoneError
from voices.spark import worker_process
from voices.spark.worker_root import worker_environment

ROGUE = Path(__file__).parent / "fakes" / "rogue_worker.py"
LOAD = {"op": "load", "role": "asr", "model_id": "Qwen/Qwen3-ASR-1.7B-hf", "revision": "a" * 40, "loop": None}
ADDED_BY_THE_SYSTEM = {"__CF_USER_TEXT_ENCODING"} if sys.platform == "darwin" else set()


@pytest.fixture
def rogue(start_worker, worker_root):
    def start(plan: dict[str, Any], **options: Any):
        (worker_root / "rogue-worker.json").write_text(json.dumps(plan))
        return start_worker(main=ROGUE, **options)

    return start


def load(worker_root: Path) -> dict[str, Any]:
    return {**LOAD, "snapshot": str(worker_root.parent / "hub" / LOAD["revision"])}


def requests_seen(worker_root: Path) -> list[dict[str, Any]]:
    log = worker_root / "rogue-requests.log"
    return [json.loads(line) for line in log.read_bytes().splitlines()] if log.exists() else []


def test_a_worker_starts_with_the_standard_descriptors_and_the_lock_alone(rogue, worker_root, service_lock):
    worker = rogue({})
    start = json.loads((worker_root / "rogue-start.json").read_text())
    lock = os.fstat(service_lock.fileno())
    assert [fd for fd, *_ in start["fds"]] == sorted({0, 1, 2, service_lock.fileno()})
    assert [entry[1:3] for entry in start["fds"] if entry[0] == service_lock.fileno()] == [[lock.st_dev, lock.st_ino]]
    environ = {key: value for key, value in start["environ"].items() if key not in ADDED_BY_THE_SYSTEM}
    assert environ == worker_environment(worker_root)
    assert (start["pid"], start["pgid"], start["ppid"]) == (worker.pid, worker.pid, os.getpid())


@pytest.mark.parametrize(
    ("hello", "ending", "status"),
    [
        ("wrong_pid", "broke_protocol", -signal.SIGTERM),
        ("wrong_pgid", "broke_protocol", -signal.SIGTERM),
        ("twice", "broke_protocol", -signal.SIGTERM),
        ("noise_first", "broke_protocol", -signal.SIGTERM),
        ("silent", "overdue", -signal.SIGTERM),
        (2, "exited", 2),
    ],
)
def test_a_worker_is_returned_only_after_a_valid_hello_from_itself(rogue, hello, ending, status):
    # Only silence is ended by the deadline. The others end on what the worker sends, however late a busy
    # machine starts it, so they keep the service's own deadline.
    deadline = {"hello_within": 0.5} if hello == "silent" else {}
    with pytest.raises(WorkerGoneError) as gone:
        rogue({"hello": hello}, **deadline)
    assert (gone.value.ending, gone.value.status) == (ending, status)


def test_a_hello_already_waiting_when_the_service_first_reads_is_taken(rogue, monkeypatch):
    real_init = worker_process.WorkerProcess.__init__

    def init_once_hello_is_waiting(self: Any, process: Any, grace: float) -> None:
        select.select([process.stdout], [], [], 10)
        real_init(self, process, grace)

    monkeypatch.setattr(worker_process.WorkerProcess, "__init__", init_once_hello_is_waiting)
    worker = rogue({})
    assert (worker.hello["pid"], worker.status) == (worker.pid, None)


def test_a_worker_that_ignores_terminate_before_its_hello_is_killed(rogue):
    with pytest.raises(WorkerGoneError) as gone:
        # Long enough for a slow start to reach the point where the worker ignores SIGTERM.
        rogue({"hello": "silent", "ignore_term": True}, hello_within=3)
    assert (gone.value.ending, gone.value.status) == ("overdue", -signal.SIGKILL)


def test_a_ready_for_another_grant_is_refused(rogue):
    worker = rogue({"ready": "wrong_grant"})
    with pytest.raises(WorkerGoneError) as gone:
        worker.open(GRANT)
    assert (gone.value.ending, worker.status) == ("broke_protocol", -signal.SIGTERM)
    assert worker.ready is None


@pytest.mark.parametrize(
    ("behaviour", "ending", "fatal_code", "status", "message"),
    [
        ("wrong_id", "broke_protocol", None, -signal.SIGTERM, "answered a request it was not asked"),
        ("twice", "broke_protocol", None, -signal.SIGTERM, "sent more than one answer"),
        ("noise_first", "broke_protocol", None, -signal.SIGTERM, "sent something that is not a valid answer"),
        ("huge", "broke_protocol", None, -signal.SIGTERM, "sent a message longer than the protocol allows"),
        ("close_stdout", "broke_protocol", None, -signal.SIGTERM, "closed its connection but kept running"),
        ("fatal_stay", "broke_protocol", "cuda_fatal", -signal.SIGTERM, "said it would stop but kept running"),
        ("silent", "overdue", None, -signal.SIGTERM, "did not answer within 1 s"),
        ("cut", "exited", None, 3, "could not read what Voices sent it"),
        ("fatal_event", "exited", "bad_frame", 3, "could not read what Voices sent it"),
    ],
)
def test_every_bad_answer_ends_the_worker_and_is_never_a_reply(
    rogue, worker_root, behaviour, ending, fatal_code, status, message
):
    worker = rogue({"replies": [behaviour]})
    worker.open(GRANT)
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(load(worker_root), 1)
    assert (gone.value.ending, gone.value.fatal_code, gone.value.status) == (ending, fatal_code, status)
    assert message in str(gone.value)
    assert worker.status == status


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (0, "The speech engine ended."),
        (1, "The speech engine failed and stopped."),
        (2, "The speech engine refused to start, because Voices started it the wrong way."),
        (3, "The speech engine could not read what Voices sent it and stopped."),
        (4, "The speech engine could not be opened on this machine."),
        (5, "The speech engine hit a GPU error and stopped."),
        (6, "The speech engine failed during a call and stopped."),
        (7, "The speech engine lost its connection to Voices and stopped."),
    ],
)
def test_every_exit_in_the_middle_of_a_call_is_a_reaped_worker(rogue, worker_root, status, message):
    worker = rogue({"replies": [status]})
    worker.open(GRANT)
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(load(worker_root), 5)
    assert (gone.value.ending, gone.value.status, str(gone.value)) == ("exited", status, message)


def test_output_while_nothing_was_asked_ends_the_worker_before_the_next_request_is_sent(rogue, worker_root):
    worker = rogue({"replies": ["stray_later"]})
    worker.open(GRANT)
    assert worker.request(load(worker_root), 5) == {"id": 1, "ok": True, "seconds": 0.0, "facts": {}}
    deadline = time.monotonic() + 10
    while not (worker_root / "rogue-stray.done").exists():
        assert time.monotonic() < deadline, "the rogue never spoke out of turn"
        time.sleep(0.02)
    with pytest.raises(WorkerGoneError) as gone:
        worker.request(load(worker_root), 5)
    assert gone.value.ending == "broke_protocol"
    assert "spoke when nothing was asked of it" in str(gone.value)
    assert [request["id"] for request in requests_seen(worker_root)] == [1]
