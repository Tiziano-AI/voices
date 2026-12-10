"""Exercise raw Host and Origin headers through the real listener admission boundary."""

import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import uvicorn
from fakes.engine import FakeEngine
from fastapi.testclient import TestClient
from starlette.types import Receive, Scope, Send
from studio_app import studio_app

from voices.domain.errors import InvalidInputError
from voices.edge.app import LaunchOptions, launch_edge_server
from voices.edge.local_admission import parse_public_origin

PUBLIC = "https://studio.example.com"


def _app(tmp_path: Path, public: str | None = None):
    origin = None if public is None else parse_public_origin(public)
    return studio_app(tmp_path, library=tmp_path / "library", public_origin=origin, spool_parent=tmp_path / "spool")


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(_app(tmp_path), base_url="http://127.0.0.1:8765") as client:
        yield client


@pytest.fixture
def public_client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(_app(tmp_path, PUBLIC), base_url="http://127.0.0.1:8765") as client:
        yield client


def _probe(key: str = "probe") -> dict[str, object]:
    """A job submission that runs nothing: its one voice does not exist, so its only stage fails at submit."""
    return {"client_key": key, "request": {"voice_ids": ["probe_voice"], "text": "Probe."}}


def _submit(client: TestClient, key: str = "probe", **headers: str):
    return client.post("/api/jobs/preview", json=_probe(key), headers=headers)


def _submitted(client: TestClient, key: str = "probe") -> bool:
    return any(job.client_key == key for job in client.app.state.context.runner.jobs())


def _assert_refused(response, status: int) -> None:
    assert response.status_code == status
    assert response.json()["error_code"] == "RequestNotAdmitted"


@pytest.mark.parametrize(
    "host",
    [
        "[::1]:8765",
        "[::1]",
        "",
        "testserver",
        "evil.example:8765",
        "localhost.evil:8765",
        "127.0.0.2:8765",
        "localhost",
        "localhost:",
        "localhost:0",
        "localhost:08765",
        "localhost:65536",
        "localhost:8766",
        "localhost:+8765",
        "localhost:８７６５",
        "localhost:8765/",
        "localhost:8765?",
        "user@localhost:8765",
        "localhost:8765,localhost:8765",
        " localhost:8765",
        "localhost:8765\t",
        "studio.example.com",
    ],
)
def test_hosts_other_than_the_two_local_names_are_refused_before_reading(client: TestClient, host: str):
    with patch("voices.edge.app.list_voice_summaries") as read_library:
        response = client.get("/api/voices", headers={"Host": host.encode("utf-8")})

    _assert_refused(response, 400)
    read_library.assert_not_called()


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "LOCALHOST:8765"])
def test_both_local_names_are_admitted_without_browser_metadata(client: TestClient, host: str):
    assert client.get("/api/voices", headers={"Host": host}).status_code == 200


def test_missing_host_is_refused(tmp_path: Path):
    app = _app(tmp_path)

    async def without_transport_host(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            # TestClient invents a Host when absent, so remove it at its ASGI seam.
            scope["headers"] = [(key, value) for key, value in scope["headers"] if key != b"host"]
        await app(scope, receive, send)

    with TestClient(without_transport_host, base_url="http://127.0.0.1:8765") as client:
        _assert_refused(client.get("/api/ui-config"), 400)


@pytest.mark.parametrize("header", ["Host", "Origin"])
def test_duplicate_authority_headers_are_refused(client: TestClient, header: str):
    value = "localhost:8765" if header == "Host" else "http://localhost:8765"
    response = client.post("/api/jobs/preview", json=_probe(), headers=[(header, value), (header, value)])

    _assert_refused(response, 400)
    assert not _submitted(client)


@pytest.mark.parametrize(
    ("host", "origin"),
    [
        ("localhost:8765", "http://127.0.0.1:8765"),
        ("127.0.0.1:8765", "http://localhost:8765"),
        ("127.0.0.1:8765", "http://[::1]:8765"),
        ("localhost:8765", "http://localhost:8766"),
        ("127.0.0.1:8765", PUBLIC),
    ],
)
def test_origin_must_carry_the_same_authority_as_host(client: TestClient, host: str, origin: str):
    """Each loopback alias used to be accepted on each header independently."""
    _assert_refused(_submit(client, Host=host, Origin=origin), 403)
    assert not _submitted(client)


@pytest.mark.parametrize("authority", ["localhost:8765", "127.0.0.1:8765", "LOCALHOST:8765"])
def test_matching_local_origin_is_admitted(client: TestClient, authority: str):
    assert _submit(client, Host=authority, Origin=f"http://{authority.lower()}").status_code == 202
    assert _submitted(client)


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "null",
        "http://[",
        "http://localhost:",
        "http://localhost:0",
        "http://localhost:notaport",
        "http://localhost:８７６５",
        "http://localhost:8765/",
        "http://localhost:8765?x=1",
        "http://localhost:8765#x",
        "http://user@localhost:8765",
        "https://localhost:8765",
        "http://localhost",
        "http://localhost:8765,http://localhost:8765",
        "http://localhost.evil:8765",
        "http://2130706433:8765",
        "http://[::ffff:127.0.0.1]:8765",
        " http://localhost:8765",
        "http://localhost:8765\t",
        "http://local\thost:8765",
        "http://localhost:8765\x00",
        "http://localhost:8765\x7f",
    ],
)
def test_malformed_origins_are_refused_before_mutation(client: TestClient, origin: str):
    response = client.post(
        "/api/jobs/preview", json=_probe(), headers={"Host": "localhost:8765", "Origin": origin.encode("utf-8")}
    )

    _assert_refused(response, 403)
    assert not _submitted(client)


@pytest.mark.parametrize("authority", [("127.0.0.1", "http://127.0.0.1"), ("localhost:80", "http://localhost")])
def test_default_http_port_is_the_same_authority(tmp_path: Path, authority: tuple[str, str]):
    with TestClient(_app(tmp_path), base_url="http://127.0.0.1") as client:
        assert _submit(client, Host=authority[0], Origin=authority[1]).status_code == 202


def test_local_client_without_origin_is_admitted(client: TestClient):
    assert client.post("/api/jobs/preview", json=_probe()).status_code == 202


def test_matching_host_and_origin_cannot_override_socket_port(client: TestClient):
    _assert_refused(_submit(client, Host="localhost:9999", Origin="http://localhost:9999"), 400)
    assert not _submitted(client)


def test_listener_socket_must_be_the_literal_loopback_address(tmp_path: Path):
    with TestClient(_app(tmp_path), base_url="http://localhost:8765") as client:
        _assert_refused(_submit(client, Host="localhost:8765"), 400)
        assert not _submitted(client)


def test_forwarded_headers_never_change_admission(client: TestClient):
    forwarded = {
        "X-Forwarded-Host": "evil.example:443",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "203.0.113.1",
        "Forwarded": 'for=203.0.113.1;host="evil.example:443";proto=https',
    }
    assert _submit(client, Origin="http://127.0.0.1:8765", **forwarded).status_code == 202
    spoofed = {"X-Forwarded-Host": "127.0.0.1:8765", "Forwarded": 'host="127.0.0.1:8765"'}
    _assert_refused(_submit(client, "spoofed", Host="evil.example:8765", **spoofed), 400)
    assert not _submitted(client, "spoofed")


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("", "must start with https://"),
        ("http://studio.example.com", "must start with https://"),
        ("HTTPS://studio.example.com", "must start with https://"),
        ("wss://studio.example.com", "must start with https://"),
        ("https://user@studio.example.com", "credentials"),
        ("https://user:secret@studio.example.com", "credentials"),
        ("https://studio.example.com/", "a path"),
        ("https://studio.example.com/studio", "a path"),
        ("https://studio.example.com?x=1", "a query"),
        ("https://studio.example.com#top", "a fragment"),
        ("https://*.example.com", "wildcard"),
        ("https://studio.example.com\n", "control character"),
        ("https://studio.example.com\x00", "control character"),
        ("https://studio .example.com", "control character"),
        ("https://Studio.example.com", "lowercase DNS hostname"),
        ("https://studio.example.com.", "lowercase DNS hostname"),
        ("https://studio", "lowercase DNS hostname"),
        ("https://203.0.113.5", "lowercase DNS hostname"),
        ("https://[::1]", "lowercase DNS hostname"),
        ("https://studio.localhost", "not localhost"),
        ("https://studio.example.com:443", "omit :443"),
        ("https://studio.example.com:65536", "port from 1 to 65535"),
        ("https://studio.example.com:0", "lowercase DNS hostname"),
    ],
)
def test_public_origin_refuses_anything_but_one_exact_https_origin(value: str, problem: str):
    with pytest.raises(InvalidInputError, match=problem):
        parse_public_origin(value)


@pytest.mark.parametrize(
    ("value", "host"),
    [(PUBLIC, "studio.example.com"), ("https://xn--bcher-kva.example:8443", "xn--bcher-kva.example:8443")],
)
def test_public_origin_accepts_a_browser_serialized_origin(value: str, host: str):
    parsed = parse_public_origin(value)
    assert (parsed.origin, parsed.host) == (value, host)


def test_public_host_is_refused_when_no_public_origin_is_set(client: TestClient):
    _assert_refused(_submit(client, Host="studio.example.com", Origin=PUBLIC), 400)
    assert not _submitted(client)


def test_public_host_reads_by_authority_alone_and_mutates_only_with_its_exact_origin(public_client: TestClient):
    host = {"Host": "studio.example.com"}
    assert public_client.get("/api/voices", headers=host).status_code == 200
    assert _submit(public_client, "allowed", Origin=PUBLIC, **host).status_code == 202
    assert _submitted(public_client, "allowed")


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:8765"},
        {"Origin": "http://studio.example.com"},
        {"Origin": f"{PUBLIC}:443"},
        {"Origin": "https://evil.example.com"},
        {"X-Forwarded-Host": "127.0.0.1:8765", "Forwarded": 'host="127.0.0.1:8765"'},
    ],
)
def test_public_mutation_never_falls_back_to_the_local_rule(public_client: TestClient, headers: dict[str, str]):
    _assert_refused(_submit(public_client, Host="studio.example.com", **headers), 403)
    assert not _submitted(public_client)


@pytest.mark.parametrize("host", ["studio.example.com:443", "studio.example.com.", "evil.example.com"])
def test_public_host_must_be_exact(public_client: TestClient, host: str):
    _assert_refused(_submit(public_client, Host=host, Origin=PUBLIC), 400)


def test_public_read_with_a_foreign_origin_is_refused(public_client: TestClient):
    with patch("voices.edge.app.list_voice_summaries") as read_library:
        response = public_client.get("/api/voices", headers={"Host": "studio.example.com", "Origin": "https://x.io"})
    _assert_refused(response, 403)
    read_library.assert_not_called()


def test_launcher_binds_the_literal_loopback_address_without_proxy_trust(tmp_path: Path):
    launch = LaunchOptions(port=8765, open_browser=False, public_origin=parse_public_origin(PUBLIC))
    with (
        patch("voices.edge.app.resolve_web_dist", return_value=None),
        patch("voices.edge.app.uvicorn.run") as run,
        patch("voices.edge.app.create_edge_app") as create,
        patch("voices.edge.app.hold_studio_jobs") as hold,
    ):
        launch_edge_server(
            engine=FakeEngine(), library=tmp_path / "library", out_dir=tmp_path / "outputs", launch=launch
        )
    assert run.call_args.kwargs["host"] == "127.0.0.1"
    assert run.call_args.kwargs["proxy_headers"] is False
    assert create.call_args.kwargs["public_origin"] == launch.public_origin
    assert create.call_args.kwargs["job_root"] is hold.return_value.__enter__.return_value
    hold.assert_called_once_with(tmp_path / "library", tmp_path / "outputs")


def test_real_listener_uses_socket_not_host_or_forwarded_headers(tmp_path: Path):
    ready = threading.Event()

    class ReadyServer(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets)
            ready.set()

    app = _app(tmp_path)
    server = ReadyServer(uvicorn.Config(app, log_level="error", proxy_headers=False))
    with socket.socket(socket.AF_INET) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            assert ready.wait(timeout=5), "Local fixture server did not start."
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                allowed = client.post(
                    "/api/jobs/preview",
                    json=_probe(),
                    headers={"Origin": f"http://127.0.0.1:{port}", "X-Forwarded-Proto": "https"},
                )
                alias = client.post(
                    "/api/jobs/preview",
                    json=_probe("alias"),
                    headers={"Host": f"localhost:{port}", "Origin": f"http://127.0.0.1:{port}"},
                )
                rejected_read = client.get(
                    "/api/voices", headers={"Host": f"evil.example:{port}", "X-Forwarded-Host": f"127.0.0.1:{port}"}
                )
            assert allowed.status_code == 202
            assert alias.status_code == 403
            assert rejected_read.status_code == 400
            assert not any(job.client_key == "alias" for job in app.state.context.runner.jobs())
            assert not (tmp_path / "library").exists()
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive(), "Local fixture server did not stop."
