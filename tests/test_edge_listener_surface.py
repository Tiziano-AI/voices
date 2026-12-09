"""What the listener exposes besides its routes: no API pages, no framing by other sites, no WebSockets."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from fakes.engine import FakeEngine
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send
from starlette.websockets import WebSocketDisconnect

from voices.edge.app import create_edge_app
from voices.edge.listener_gate import GatePolicy, ListenerGate

FRAMING = {"content-security-policy": "frame-ancestors 'none'", "x-frame-options": "DENY"}


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    web_dist = tmp_path / "dist"
    (web_dist / "assets").mkdir(parents=True)
    (web_dist / "index.html").write_text("<!doctype html><title>Voices</title>", encoding="utf-8")
    (web_dist / "assets" / "app.js").write_text("console.log('studio');", encoding="utf-8")
    app = create_edge_app(
        engine=FakeEngine(),
        library=tmp_path / "library",
        out_dir=tmp_path / "outputs",
        web_dist=web_dist,
        spool_parent=tmp_path / "spool",
    )
    with TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False) as client:
        yield client


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_no_interactive_api_pages_are_served(client: TestClient, path: str):
    response = client.get(path)

    assert response.status_code == 404
    assert b"swagger" not in response.content.lower() and b"openapi" not in response.content.lower()


@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("GET", "/", {}, 200),
        ("GET", "/assets/app.js", {}, 200),
        ("GET", "/missing.html", {}, 404),
        ("GET", "/api/voices", {}, 200),
        ("GET", "/api/voices/missing_voice", {}, 404),
        ("GET", "/", {"Host": "evil.example:8765"}, 400),
        ("POST", "/api/operations/x/cancel", {"Origin": "https://evil.example"}, 403),
        ("POST", "/api/preview", {"Content-Length": str(2 * 1024 * 1024)}, 413),
    ],
)
def test_every_response_refuses_to_be_framed_by_another_site(
    client: TestClient, method: str, path: str, headers: dict[str, str], status: int
):
    """Before, nothing stopped another site from framing the studio page and steering clicks inside it."""
    response = client.request(method, path, headers=headers)

    assert response.status_code == status
    for name, value in FRAMING.items():
        assert response.headers[name] == value, name


def test_an_unhandled_error_still_leaves_with_the_gate_headers(client: TestClient):
    """FastAPI answers an unhandled error outside its user middleware, so the gate must wrap that layer too."""
    with patch("voices.edge.app.list_voice_summaries", side_effect=RuntimeError("bug")):
        response = client.get("/api/voices")

    assert response.status_code == 500
    for name, value in {**FRAMING, "cache-control": "private, no-store"}.items():
        assert response.headers[name] == value, name


def test_websocket_handshakes_are_refused(client: TestClient):
    with pytest.raises(WebSocketDisconnect) as refused, client.websocket_connect("/api/voices"):
        pass
    assert refused.value.code == 1008


def _gate() -> tuple[ListenerGate, list[Scope]]:
    reached: list[Scope] = []

    async def app(scope: Scope, _receive: Receive, _send: Send) -> None:
        reached.append(scope)

    policy = GatePolicy(public=None, body_max=1024, uploads={}, max_uploads=1, spool_budget=0)
    return ListenerGate(app, policy), reached


async def _never_receive() -> Message:
    raise AssertionError("The gate must not read from a refused connection.")


def test_websocket_scopes_never_reach_the_app():
    gate, reached = _gate()
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {"type": "websocket", "path": "/api/voices", "headers": [(b"host", b"127.0.0.1:8765")]}
    asyncio.run(gate(scope, _never_receive, send))

    assert sent == [{"type": "websocket.close", "code": 1008}]
    assert reached == []


def test_unknown_connection_types_are_refused_not_passed_on():
    gate, reached = _gate()

    async def send(_message: Message) -> None:
        raise AssertionError("Nothing is sent on an unknown connection type.")

    with pytest.raises(RuntimeError, match="does not serve ASGI 'webtransport' connections"):
        asyncio.run(gate({"type": "webtransport", "path": "/"}, _never_receive, send))
    assert reached == []
