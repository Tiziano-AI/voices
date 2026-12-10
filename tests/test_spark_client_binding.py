"""Loopback connection binding for ``ServiceClient``: after ``connect()``, payloads stay on the exact TCP connection
that passed ``GET /api/service``, and a closed connection re-identifies before any mutation or audio is sent."""

import http.server
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import voices
from voices.domain.errors import ServiceControlError, ServiceVersionMismatchError
from voices.runtime_identity import source_sha256
from voices.spark.client import ServiceClient
from voices.spark.follow import Follower

SOURCE = source_sha256(Path(voices.__file__).parent)
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC).isoformat()
JOB = "0123456789abcdef" * 2


class _LoopbackServer:
    """Real HTTP/1.1 loopback server recording every received request and its TCP client port."""

    def __init__(
        self,
        *,
        port: int = 0,
        library: str = "/home/v/voices-a",
        outputs: str = "/home/v/outputs-a",
        source: str = SOURCE,
        close_after_service: bool = False,
        drop_first_post: bool = False,
    ) -> None:
        self.library = library
        self.outputs = outputs
        self.source = source
        self.close_after_service = close_after_service
        self.drop_first_post = drop_first_post
        self.received: list[tuple[str, tuple[str, int]]] = []
        self._active_sockets: list[Any] = []
        outer = self

        class _Server(http.server.ThreadingHTTPServer):
            allow_reuse_address = True

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def setup(self) -> None:
                super().setup()
                outer._active_sockets.append(self.connection)

            def do_GET(self) -> None:
                outer.received.append((f"GET {self.path}", self.client_address))
                if self.path == "/api/service":
                    body = json.dumps(outer._service_payload()).encode()
                    self._reply(200, body, close=outer.close_after_service)
                    return
                if self.path.startswith(f"/api/jobs/{JOB}"):
                    self._reply(200, json.dumps(_job_view("done", 2)).encode())
                    return
                self._reply(404, b'{"error_code":"NotFound","detail":"missing"}')

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                outer.received.append((f"POST {self.path}", self.client_address))
                if outer.drop_first_post:
                    outer.drop_first_post = False
                    self.close_connection = True
                    return  # Drop without sending any HTTP response.
                self._reply(202, json.dumps(_job_view("queued", 1)).encode())

            def _reply(self, status: int, body: bytes, *, close: bool = False) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if close:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(body)

        self._httpd = _Server(("127.0.0.1", port), _Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    def _service_payload(self) -> dict[str, Any]:
        queue = {"waiting": 0, "running": 0, "ended": 0, "stalled": None, "cancels_held": 0, "problems": []}
        return {
            "home": "spark", "version": voices.__version__, "source_sha256": self.source,
            "library": self.library, "outputs": self.outputs, "queue": queue,
        }  # fmt: skip

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        for sock in self._active_sockets:
            try:
                sock.shutdown(2)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)


def _job_view(state: str, revision: int) -> dict[str, Any]:
    stage = {"index": 0, "state": "done" if state == "done" else "pending", "since": NOW}
    return {
        "id": JOB, "kind": "render", "state": state, "since": NOW, "submitted_at": NOW, "revision": revision,
        "cancel_requested": False, "cancel_held": False, "reason": None, "ahead": 0, "observed_at": NOW,
        "stages": [stage],
    }  # fmt: skip


def test_connect_and_follow_up_mutation_share_one_tcp_connection():
    server = _LoopbackServer()
    try:
        with ServiceClient(server.port) as client:
            client.connect()
            client.request("POST", "/api/jobs/render", json={"client_key": "k1", "request": {}})
            client.request("GET", f"/api/jobs/{JOB}")
        assert [route for route, _ in server.received] == [
            "GET /api/service",
            "POST /api/jobs/render",
            f"GET /api/jobs/{JOB}",
        ]
        # All three requests traveled on the exact same TCP client connection.
        assert len({addr for _, addr in server.received}) == 1
    finally:
        server.close()


@pytest.mark.parametrize(
    ("replacement", "refused"),
    [
        ({"library": "/home/v/voices-b"}, ServiceControlError),
        ({"source": "f" * 64}, ServiceVersionMismatchError),
    ],
    ids=["different library", "different source"],
)
def test_another_listener_taking_the_port_after_connect_receives_no_mutation(replacement, refused):
    first = _LoopbackServer()
    port = first.port
    second: _LoopbackServer | None = None
    try:
        with ServiceClient(port) as client:
            client.connect()
            first.close()
            second = _LoopbackServer(port=port, **replacement)
            with pytest.raises(refused):
                client.request("POST", "/api/jobs/render", json={"client_key": "k1", "request": {"secret": "audio"}})
        assert [route for route, _ in second.received] == ["GET /api/service"]
    finally:
        first.close()
        if second is not None:
            second.close()


def test_same_identity_service_restart_reidentifies_before_sending_follow_up_request():
    first = _LoopbackServer()
    port = first.port
    restarted: _LoopbackServer | None = None
    try:
        with ServiceClient(port) as client:
            client.connect()
            first.close()
            restarted = _LoopbackServer(port=port)
            client.request("POST", "/api/jobs/render", json={"client_key": "k1", "request": {}})
        assert [route for route, _ in restarted.received] == ["GET /api/service", "POST /api/jobs/render"]
        assert len({addr for _, addr in restarted.received}) == 1
    finally:
        first.close()
        if restarted is not None:
            restarted.close()


def test_follower_reconnect_aborts_when_another_service_replaces_dropped_listener():
    first = _LoopbackServer(drop_first_post=True)
    port = first.port
    second: _LoopbackServer | None = None
    told: list[str] = []

    def swap_during_pause(_seconds: float) -> None:
        nonlocal second
        if second is None:
            first.close()
            second = _LoopbackServer(port=port, library="/home/v/other-voices")

    try:
        with ServiceClient(port) as client:
            client.connect()
            follower = Follower(client, told.append, clock=lambda: 0.0, pause=swap_during_pause)
            with pytest.raises(ServiceControlError, match="Another Voices now answers"):
                follower.run("/api/jobs/render", lambda key: {"json": {"client_key": key, "request": {}}})
        assert second is not None
        assert [route for route, _ in second.received] == ["GET /api/service"]
    finally:
        first.close()
        if second is not None:
            second.close()


def test_listener_closing_connection_after_identify_is_refused_with_no_mutation_sent():
    server = _LoopbackServer(close_after_service=True)
    try:
        with ServiceClient(server.port) as client:
            client.connect()
            with pytest.raises(ServiceControlError, match="closed the connection after identifying itself"):
                client.request("POST", "/api/jobs/render", json={"client_key": "k1", "request": {}})
        assert all(route == "GET /api/service" for route, _ in server.received)
    finally:
        server.close()


def test_first_mutation_via_release_identifies_on_the_same_connection_and_refuses_wrong_source():
    good = _LoopbackServer()
    bad = _LoopbackServer(source="f" * 64)
    try:
        with ServiceClient(bad.port) as client:
            with pytest.raises(ServiceVersionMismatchError):
                client.release()
        assert [route for route, _ in bad.received] == ["GET /api/service"]
        # A matching listener answers GET /api/service then POST /api/service/release on one TCP connection.
        with ServiceClient(good.port) as client:
            client.connect()
            client.request("POST", "/api/jobs/render", json={"client_key": "k1", "request": {}})
        assert len({addr for _, addr in good.received}) == 1
    finally:
        good.close()
        bad.close()
