"""A command that loses its listener mid-way: Ctrl-C before the submit was answered looks the job up by its key and
cancels it only if it exists, never sending the submit again; after a lost connection the listener is identified
before anything more is sent, and another Voices gets nothing. Each fake listener records every request it receives.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

import voices
from voices.domain.errors import (
    EXIT_INTERRUPTED,
    CommandInterruptedError,
    JobCancelledError,
    ServiceControlError,
    ServiceVersionMismatchError,
)
from voices.edge.job_views import JobView
from voices.runtime_identity import source_sha256
from voices.spark.client import ServiceClient
from voices.spark.follow import Follower

JOB = "0123456789abcdef" * 2
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC).isoformat()
SOURCE = source_sha256(Path(voices.__file__).parent)
SUBMIT = "POST /api/jobs/render"


def job_view(state: str, revision: int) -> dict[str, Any]:
    stage = {"index": 0, "state": state if state in ("done", "cancelled") else "pending", "since": NOW}
    return {
        "id": JOB, "kind": "render", "state": state, "since": NOW, "submitted_at": NOW, "revision": revision,
        "cancel_requested": state == "cancelled", "cancel_held": False, "reason": None, "ahead": 0,
        "observed_at": NOW, "stages": [stage],
    }  # fmt: skip


class FakeListener:
    """A Voices listener that keeps one job per client key and records every request that reaches it, as ``METHOD
    path?query``. Its first submit meets ``first_submit``: ``"ctrl-c before"`` (Ctrl-C before it arrived),
    ``"ctrl-c after"`` (it arrived and made the job, then Ctrl-C came before the answer) or ``"drop"`` (it arrived
    and made the job, and the answer was lost; ``after_drop`` then changes what answers). Later submits are answered;
    a job, once asked about, has finished."""

    def __init__(self, first_submit: str, after_drop: Callable[["FakeListener"], None] | None = None) -> None:
        self.first_submit: str | None = first_submit
        self.after_drop = after_drop
        self.library, self.source = "/home/v/voices", SOURCE
        self.received: list[str] = []
        self.jobs: dict[str, dict[str, Any]] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        route = f"{request.method} {request.url.path}"
        first, self.first_submit = (self.first_submit, None) if route == SUBMIT else (None, self.first_submit)
        if first == "ctrl-c before":
            raise KeyboardInterrupt
        self.received.append(f"{route}?{request.url.query.decode()}" if request.url.query else route)
        if route == "GET /api/service":
            return httpx.Response(200, json=self._service())
        if route == SUBMIT:
            made = self.jobs.setdefault(json.loads(request.content)["client_key"], job_view("queued", 1))
            if first == "ctrl-c after":
                raise KeyboardInterrupt
            if first == "drop":
                if self.after_drop is not None:
                    self.after_drop(self)
                raise httpx.ReadError("The connection was lost before the answer came.", request=request)
            return httpx.Response(202, json=made)
        if route == "GET /api/jobs":
            found = self.jobs.get(request.url.params["client_key"])
            return httpx.Response(200, json=[] if found is None else [found])
        if route == f"POST /api/jobs/{JOB}/cancel":
            return httpx.Response(200, json=job_view("cancelled", 2))
        if route == f"GET /api/jobs/{JOB}":
            return httpx.Response(200, json=job_view("done", 2))
        return httpx.Response(404, json={"error_code": "NotFound", "detail": route})

    def _service(self) -> dict[str, Any]:
        queue = {"waiting": 0, "running": 0, "ended": 0, "stalled": None, "cancels_held": 0, "problems": []}
        return {
            "home": "spark", "version": voices.__version__, "source_sha256": self.source, "library": self.library,
            "outputs": "/home/v/outputs", "queue": queue,
        }  # fmt: skip


def run(listener: FakeListener, told: list[str]) -> JobView:
    """Identify the listener, as every command does before its first job, then submit a render and follow it."""
    client = ServiceClient(transport=httpx.MockTransport(listener.handle))
    client.connect()
    listener.received.clear()
    follower = Follower(client, told.append, clock=lambda: 0.0, pause=lambda _seconds: None)
    return follower.run("/api/jobs/render", lambda key: {"json": {"client_key": key, "request": {}}})


def test_ctrl_c_after_the_submit_arrived_finds_its_job_by_key_and_cancels_it_without_submitting_again():
    listener, told = FakeListener("ctrl-c after"), []

    with pytest.raises(JobCancelledError) as cancelled:
        run(listener, told)

    [key] = listener.jobs
    assert listener.received == [
        SUBMIT,
        "GET /api/service",
        f"GET /api/jobs?client_key={key}",
        f"POST /api/jobs/{JOB}/cancel",
    ]
    assert cancelled.value.exit_code == EXIT_INTERRUPTED
    assert told == [f"Cancelling job {JOB}."]


def test_ctrl_c_before_the_submit_arrived_sends_nothing_that_could_queue_it_and_says_so():
    """Before, Ctrl-C here sent the submit again to learn its job, so a submit the listener never saw queued it."""
    listener, told = FakeListener("ctrl-c before"), []

    with pytest.raises(CommandInterruptedError) as stopped:
        run(listener, told)

    assert listener.jobs == {}
    assert [request.split("?")[0] for request in listener.received] == ["GET /api/service", "GET /api/jobs"]
    assert "it has no job from this command, and nothing more was sent" in str(stopped.value)
    assert stopped.value.exit_code == EXIT_INTERRUPTED


def test_a_lost_answer_to_a_submit_is_sent_again_under_its_key_once_the_listener_is_identified():
    listener, told = FakeListener("drop"), []

    ended = run(listener, told)

    assert len(listener.jobs) == 1 and ended.id == JOB
    assert listener.received[:3] == [SUBMIT, "GET /api/service", SUBMIT]
    assert "The Voices service answers again." in told


def _another_library(listener: FakeListener) -> None:
    listener.library = "/home/other/voices"


def _other_source(listener: FakeListener) -> None:
    listener.source = "f" * 64


@pytest.mark.parametrize(
    ("after_drop", "refused"),
    [(_another_library, ServiceControlError), (_other_source, ServiceVersionMismatchError)],
    ids=["another library", "other source"],
)
def test_after_a_lost_connection_another_voices_on_that_port_is_sent_nothing(after_drop, refused):
    """Before, the submit went again to whatever answered on the port next."""
    listener, told = FakeListener("drop", after_drop), []

    with pytest.raises(refused) as stopped:
        run(listener, told)

    assert listener.received == [SUBMIT, "GET /api/service"]
    assert "It may have queued the job before the connection was lost" in str(stopped.value)
