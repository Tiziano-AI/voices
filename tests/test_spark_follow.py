"""Following one job on a listener whose answers a test scripts: what a person is told while it waits (the jobs
ahead, the lane's reasons, a paused queue), that a wait says whether it last saw the queue paused, that a listener
gone longer than the reconnect window ends the command with the job named, never sent again, and that a second
Ctrl-C stops following a cancel without sending anything more."""

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from voices.domain.errors import EXIT_INTERRUPTED, CommandInterruptedError, ServiceNotRunningError
from voices.spark.client import ServiceClient
from voices.spark.follow import RECONNECT_SECONDS, Follower

JOB = "0123456789abcdef" * 2
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC).isoformat()
PAUSED = (
    "The queue is paused because Voices cannot save its work in /home/v/.local/state/voices (No space left on "
    "device). Free some disk space or fix that folder, and it carries on by itself."
)


def view(state: str, revision: int, reason: tuple[str, str] | None = None, ahead: int = 0) -> dict[str, Any]:
    waits = None if reason is None else {"code": reason[0], "text": reason[1], "holder": None, "since": NOW}
    stage = {"index": 0, "state": "done" if state == "done" else "running" if state == "running" else "pending"}
    return {
        "id": JOB, "kind": "render", "state": state, "since": NOW, "submitted_at": NOW, "revision": revision,
        "cancel_requested": False, "cancel_held": False, "reason": waits, "ahead": ahead, "observed_at": NOW,
        "stages": [{**stage, "since": NOW}],
    }  # fmt: skip


def scripted(answers: list[dict[str, Any]], asked: list[httpx.Request]) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(202 if request.method == "POST" else 200, json=answers.pop(0))

    return httpx.MockTransport(answer)


def test_a_person_is_told_the_jobs_ahead_the_paused_queue_and_the_work_and_each_wait_says_what_it_saw():
    asked: list[httpx.Request] = []
    answers = [
        view("queued", 1, ("behind_job", "Waiting for the jobs submitted before it."), ahead=2),
        view("queued", 2, ("queue_stalled", PAUSED)),
        view("running", 3),
        view("done", 4),
    ]
    told: list[str] = []
    jobs = Follower(ServiceClient(transport=scripted(answers, asked)), told.append)

    ended = jobs.run("/api/jobs/render", lambda key: {"json": {"client_key": key, "request": {}}})

    assert ended.state == "done"
    assert told == ["Waiting for the jobs submitted before it. (2 ahead of it)", PAUSED, "Speaking."]
    waits = [dict(request.url.params) for request in asked[1:]]
    assert waits == [
        {"wait": "25.0", "revision": "1", "stalled": "false"},
        {"wait": "25.0", "revision": "2", "stalled": "true"},  # It last saw the queue paused.
        {"wait": "25.0", "revision": "3", "stalled": "false"},
    ]


def test_a_listener_gone_past_the_reconnect_window_ends_the_wait_naming_the_job_and_nothing_is_sent_again():
    sent: list[str] = []
    now = [0.0]

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        if request.method == "POST":
            return httpx.Response(202, json=view("queued", 1, ("behind_job", "Waiting.")))
        raise httpx.ConnectError("Connection refused", request=request)

    def pause(seconds: float) -> None:
        now[0] += seconds

    told: list[str] = []
    jobs = Follower(ServiceClient(transport=httpx.MockTransport(answer)), told.append, lambda: now[0], pause)

    with pytest.raises(ServiceNotRunningError) as gone:
        jobs.run("/api/jobs/render", lambda key: {"json": {"client_key": key, "request": {}}})

    assert sent.count("POST") == 1 and now[0] >= RECONNECT_SECONDS
    assert f"`voices jobs wait {JOB}`" in str(gone.value) and "`voices service start`" in str(gone.value)
    assert told[-1].startswith("The Voices service is not running") and "Trying again" in told[-1]


def test_a_second_ctrl_c_stops_following_the_cancel_names_the_job_and_sends_nothing_more():
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            return httpx.Response(202, json=view("running", 1 if request.url.path == "/api/jobs/render" else 2))
        raise KeyboardInterrupt  # Ctrl-C while the command waits for the job, then while it follows the cancel.

    told: list[str] = []
    jobs = Follower(ServiceClient(transport=httpx.MockTransport(answer)), told.append)

    with pytest.raises(CommandInterruptedError) as stopped:
        jobs.run("/api/jobs/render", lambda key: {"json": {"client_key": key, "request": {}}})

    assert sent == [
        "POST /api/jobs/render",
        f"GET /api/jobs/{JOB}",
        f"POST /api/jobs/{JOB}/cancel",
        f"GET /api/jobs/{JOB}",
    ]
    assert (stopped.value.code, stopped.value.exit_code) == ("interrupted", EXIT_INTERRUPTED)
    assert f"`voices jobs show {JOB}`" in str(stopped.value) and told == ["Speaking.", f"Cancelling job {JOB}."]
