"""A caller whose submit got no answer looks its key up, and a submit whose caller has gone makes no job, so the
lookup's answer holds: it finds the job, or that request never makes one."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers import seed_voice
from starlette.types import Message
from studio_app import studio_client, submit

LINE = {"voice_id": "test_voice", "text": "Hold the line."}


@pytest.fixture
def studio(tmp_path: Path):
    seed_voice(tmp_path / "voices")
    with studio_client(tmp_path) as client:
        yield client


def _keyed(client: TestClient, key: str) -> list[dict]:
    response = client.get("/api/jobs", params={"client_key": key})
    assert response.status_code == 200, response.text
    return response.json()


def test_a_key_is_looked_up_without_making_a_job(studio):
    assert _keyed(studio, "render-1") == []
    assert studio.get("/api/jobs").json() == []

    made = submit(studio, "render", LINE, key="render-1")

    assert [view["id"] for view in _keyed(studio, "render-1")] == [made["id"]]
    assert _keyed(studio, "render-2") == []
    assert [view["id"] for view in studio.get("/api/jobs").json()] == [made["id"]]


@pytest.mark.parametrize(
    "params", [{"client_key": "has space"}, {"client_key": "render-1", "watch": "0123456789abcdef0123456789abcdef:1"}]
)
def test_a_lookup_takes_one_well_formed_key_alone(studio, params):
    response = studio.get("/api/jobs", params=params)

    assert response.status_code == 400
    assert response.json()["error_code"] == "InvalidInputError"


def _post_and_leave(client: TestClient, path: str, body: bytes) -> list[Message]:
    """Send one whole JSON request, then leave: every later read of the connection says the caller is gone."""
    sent: list[Message] = []
    bodies = iter([{"type": "http.request", "body": body, "more_body": False}])

    async def receive() -> Message:
        return next(bodies, {"type": "http.disconnect"})

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1:8765"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8765),
        "state": {},
    }
    assert client.portal is not None
    client.portal.call(client.app, scope, receive, send)
    return sent


def test_a_submit_whose_caller_has_gone_makes_no_job_and_a_retry_of_its_key_does(studio):
    """Before, the job was made whether or not anyone still waited, so a lookup that found none could be wrong."""
    body = json.dumps({"client_key": "render-1", "request": LINE}).encode()

    sent = _post_and_leave(studio, "/api/jobs/render", body)

    assert sent[0]["status"] == 400
    assert json.loads(sent[1]["body"])["detail"].startswith("Nothing was queued")
    assert _keyed(studio, "render-1") == []
    assert studio.get("/api/jobs").json() == []
    retried = submit(studio, "render", LINE, key="render-1")
    assert [view["id"] for view in _keyed(studio, "render-1")] == [retried["id"]]
