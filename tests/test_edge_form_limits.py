"""Upload limits: bytes counted as received, parts and fields, upload slots and space, attempt-owned files."""

import asyncio
import os
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send
from studio_app import BASE_URL, decoder, studio_app

from voices import config
from voices.domain.errors import AudioConversionError, PreviewStorageError
from voices.edge import app as edge_app
from voices.edge.storage import StudioSpool

UPLOAD_ROUTES = [
    ("/api/jobs/review", "audio"), ("/api/design/pack", "file"), ("/api/jobs/transcribe", "audio"),
    ("/api/clone/save-file", "audio"),
]  # fmt: skip
CAPPED_ROUTES = [*UPLOAD_ROUTES, ("/api/jobs/align", "audio")]  # Align's text part has its own, larger cap.


@pytest.fixture
def studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A studio whose upload body cap is 4 KiB plus a 1 KiB form allowance; nothing downstream may run."""
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 4096)
    monkeypatch.setattr(edge_app, "UPLOAD_FORM_ALLOWANCE_BYTES", 1024)
    with TestClient(studio_app(tmp_path, spool_parent=tmp_path / "spool"), base_url=BASE_URL) as client:
        yield client


@pytest.fixture
def untouched(studio: TestClient, tmp_path: Path) -> Iterator[TestClient]:
    """The small-cap studio, proving that no refused upload reaches decoding, review, prompts or the library."""
    yield from _untouched(studio, tmp_path)


@pytest.fixture
def untouched_default(tmp_path: Path) -> Iterator[TestClient]:
    """A studio with the shipped caps, under the same proof."""
    with TestClient(studio_app(tmp_path, spool_parent=tmp_path / "spool"), base_url=BASE_URL) as client:
        yield from _untouched(client, tmp_path)


def _untouched(client: TestClient, tmp_path: Path) -> Iterator[TestClient]:
    with (
        patch("voices.workflow.clone_voice.normalize_upload_audio") as decode,
        patch("voices.workflow.transcribe_speech.normalize_upload_audio") as heard,
        patch("voices.edge.service.load_prompts") as prompts,
    ):
        yield client
    decode.assert_not_called()
    heard.assert_not_called()
    prompts.assert_not_called()
    assert not (tmp_path / "voices").exists()
    assert _attempts(client) == []
    assert client.get("/api/jobs").json() == []


def _attempts(client: TestClient) -> list[Path]:
    return list(client.app.state.context.spool.root.glob("*"))


def _upload(key: str = "take") -> dict[str, object]:
    return {"files": {"audio": ("take.webm", b"x")}, "data": {"client_key": key}}


def test_testclient_uses_supported_httpx2_transport(studio: TestClient):
    assert isinstance(studio, httpx2.Client)
    response = studio.get("/api/ui-config")
    assert isinstance(response, httpx2.Response)
    assert response.status_code == 200


@pytest.mark.parametrize(("path", "field"), CAPPED_ROUTES)
@pytest.mark.parametrize("framing", ["declared", "lying", "chunked"])
def test_body_cap_counts_bytes_received_before_multipart_parsing(
    untouched: TestClient, path: str, field: str, framing: str
):
    """The old preflight trusted Content-Length; a smaller declared length or none let the parser spool it all.

    A declared oversize is refused before any byte is read, in the same envelope as an overrun counted later.
    """
    request = untouched.build_request("POST", path, files={field: ("take.webm", b"x" * 8192)})
    body = request.read()
    headers = {"Content-Type": request.headers["content-type"]}
    if framing == "lying":
        headers["Content-Length"] = "512"
    response = untouched.send(
        untouched.build_request(
            "POST", path, content=iter([body]) if framing == "chunked" else body, headers=headers or None
        )
    )

    assert response.status_code == 413
    assert response.json() == {"error_code": "RequestTooLarge", "detail": "Upload exceeds the 0 MiB local limit."}


@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_json_bodies_have_their_own_cap(untouched: TestClient, framing: str):
    oversized = b'{"client_key":"k","request":{"voice_ids":["v"],"text":"' + b"x" * (1024 * 1024) + b'"}}'
    with patch("voices.jobs.runner.capture") as preview:
        response = untouched.post(
            "/api/jobs/preview",
            content=iter([oversized]) if framing == "chunked" else oversized,
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 413
    assert response.json() == {"error_code": "RequestTooLarge", "detail": "Request body is too large."}
    preview.assert_not_called()


def test_a_body_longer_than_it_declared_is_refused_even_under_the_cap(untouched: TestClient):
    request = untouched.build_request("POST", "/api/jobs/review", files={"audio": ("take.webm", b"x" * 1024)})
    headers = {"Content-Type": request.headers["content-type"], "Content-Length": "100"}
    response = untouched.send(
        untouched.build_request("POST", "/api/jobs/review", content=request.read(), headers=headers)
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "The request body is longer than its Content-Length."


@pytest.mark.parametrize("lengths", [["12", "12"], ["+12"], ["1_2"], ["１２"], [""]])
def test_a_malformed_content_length_is_refused_before_reading(untouched: TestClient, lengths: list[str]):
    headers = [(b"Content-Type", b"application/json"), *((b"Content-Length", value.encode()) for value in lengths)]
    response = untouched.post("/api/jobs/preview", content=b"{}" * 6, headers=headers)

    assert response.status_code == 400
    assert response.json()["error_code"] == "RequestNotAdmitted"


@pytest.mark.parametrize("path", ["/api/jobs/preview", "/api/jobs/review"])
def test_a_content_length_too_long_to_convert_is_refused_in_the_envelope(untouched: TestClient, path: str):
    """Before, a declared length of more than 4300 digits made the gate's conversion raise instead of refusing."""
    headers = [(b"Content-Type", b"application/json"), (b"Content-Length", b"9" * 5000)]
    response = untouched.post(path, content=b"{}", headers=headers)

    assert response.status_code == 413
    assert response.json() == {"error_code": "RequestTooLarge", "detail": response.json()["detail"]}
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-frame-options"] == "DENY"


def test_leading_zeros_do_not_make_a_short_content_length_long(untouched: TestClient):
    headers = [(b"Content-Type", b"application/json"), (b"Content-Length", b"0" * 5000 + b"2")]
    response = untouched.post("/api/jobs/preview", content=b"{}", headers=headers)

    assert response.status_code == 400  # Admitted at the gate; the empty request is the route's to refuse.
    assert response.json()["error_code"] == "RequestValidationError"


@pytest.mark.parametrize(("path", "field"), UPLOAD_ROUTES)
@pytest.mark.parametrize(
    ("files", "data", "detail"),
    [
        pytest.param(2, {}, "Too many files. Maximum number of files is 1.", id="two-files"),
        pytest.param(1, {f"f{index}": "x" for index in range(7)}, "Too many fields. Maximum number", id="seven-fields"),
        pytest.param(1, {"language": "x" * (64 * 1024 + 1)}, "Part exceeded maximum size of 64KB.", id="big-field"),
    ],
)
def test_multipart_parts_and_fields_are_capped(
    untouched_default: TestClient, path: str, field: str, files: int, data: dict[str, str], detail: str
):
    parts = [(field, (f"take{index}.webm", b"x")) for index in range(files)]
    response = untouched_default.post(path, files=parts, data=data)

    assert response.status_code == 400
    assert response.json()["error_code"] == "RequestValidationError"
    assert response.json()["detail"].startswith(detail)


@pytest.mark.parametrize(("path", "field"), CAPPED_ROUTES)
def test_urlencoded_bodies_within_limits_still_need_the_file(untouched: TestClient, path: str, field: str):
    response = untouched.post(
        path, content=b"language=English", headers={"Content-Type": "application/x-www-form-urlencoded"}
    )

    assert response.status_code == 400
    assert field in response.json()["detail"] and "Field required" in response.json()["detail"]


def test_concurrent_uploads_beyond_the_cap_are_refused_before_their_bodies_are_read(studio: TestClient):
    entered = threading.Semaphore(0)
    release = threading.Event()

    decode = decoder()

    def held_decode(*args: object, **kwargs: object) -> float:
        entered.release()
        release.wait(timeout=5)
        return decode(*args, **kwargs)

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=studio.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:

            def upload(key: str) -> asyncio.Task[httpx.Response]:
                return asyncio.create_task(client.post("/api/jobs/review", **_upload(key)))

            held = [upload(f"held-{index}") for index in range(config.MAX_CONCURRENT_UPLOADS)]
            for _ in held:
                await asyncio.to_thread(entered.acquire, timeout=5)
            refused = await client.post("/api/jobs/review", **_upload("refused"))
            release.set()
            return [refused.status_code, *[(await task).status_code for task in held]]

    with patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=held_decode):
        statuses = asyncio.run(run())

    assert statuses == [429, *[202] * config.MAX_CONCURRENT_UPLOADS]


@pytest.mark.parametrize("spare", [0, -1])
def test_each_upload_reserves_its_worst_case_spool_share_before_its_body_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spare: int
):
    """Two copies of the body (the parser's and the attempt's) plus decoded audio; no declared length counts the cap.

    The second upload fits a budget of exactly both shares; one byte less refuses it unread, until the first ends.
    """
    decoded = 1000
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 4096)
    monkeypatch.setattr(edge_app, "UPLOAD_FORM_ALLOWANCE_BYTES", 1024)
    monkeypatch.setattr(edge_app, "upload_decoded_max_bytes", lambda: decoded)
    monkeypatch.setattr(edge_app, "upload_16k_max_bytes", lambda: decoded)
    form = httpx.Request(
        "POST", f"{BASE_URL}/", files={"audio": ("take.webm", b"x" * 100)}, data={"client_key": "same-take"}
    )
    body, content_type = form.read(), form.headers["content-type"]
    held_share, second_share = 2 * (4096 + 1024) + decoded, 2 * len(body) + decoded
    monkeypatch.setattr(config, "MAX_UPLOAD_SPOOL_BYTES", held_share + second_share + spare)
    app = studio_app(tmp_path, spool_parent=tmp_path / "spool")
    entered, release, bodies_read = threading.Event(), threading.Event(), set[bytes]()
    decode = decoder()

    def held_decode(*args: object, **kwargs: object) -> float:
        if not entered.is_set():
            entered.set()
            release.wait(timeout=5)
        return decode(*args, **kwargs)

    async def spy(scope: Scope, receive: Receive, send: Send) -> None:
        probe = dict(scope["headers"]).get(b"x-probe", b"")

        async def receive_spied() -> Message:
            bodies_read.add(probe)
            return await receive()

        await app(scope, receive_spied, send)

    async def run() -> list[httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=spy), base_url="http://127.0.0.1:8765"
        ) as client:

            def post(probe: str, content: bytes | AsyncIterator[bytes]) -> Awaitable[httpx.Response]:
                headers = {"Content-Type": content_type, "X-Probe": probe}
                return client.post("/api/jobs/review", content=content, headers=headers)

            async def unannounced() -> AsyncIterator[bytes]:
                yield body

            held = asyncio.create_task(post("held", unannounced()))
            await asyncio.to_thread(entered.wait, 5)
            second = await post("second", body)
            release.set()
            return [second, await held, await post("after", body)]

    with patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=held_decode):
        second, held, after = asyncio.run(run())

    assert (held.status_code, after.status_code) == (202, 202)
    if spare == 0:
        assert second.status_code == 202
        assert bodies_read == {b"held", b"second", b"after"}
    else:
        assert second.status_code == 429
        assert second.json() == {
            "error_code": "UploadBusy",
            "detail": "Other uploads are using the studio's temporary space. Try again when they finish.",
        }
        assert bodies_read == {b"held", b"after"}, "The refused upload's body is never read."


def test_a_spool_budget_that_cannot_hold_one_full_upload_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Two full bodies fit a prompt pack but not an audio upload, whose decoded audio counts too."""
    monkeypatch.setattr(
        config, "MAX_UPLOAD_SPOOL_BYTES", 2 * (config.MAX_UPLOAD_BYTES + edge_app.UPLOAD_FORM_ALLOWANCE_BYTES)
    )
    with pytest.raises(ValueError, match="cannot hold one full upload to /api/jobs/review"):
        studio_app(tmp_path, spool_parent=tmp_path / "spool")
    assert not (tmp_path / "spool").exists()


def test_failed_decode_reclaims_its_attempt_without_touching_kept_takes(studio: TestClient):
    with patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()):
        live = studio.post("/api/jobs/review", **_upload("live")).json()
    with patch(
        "voices.workflow.clone_voice.normalize_upload_audio", side_effect=AudioConversionError("corrupt")
    ) as decode:
        failed = studio.post("/api/jobs/review", **_upload("failed"))

    assert failed.status_code == 503
    assert decode.call_args.args[0].name == "upload"
    assert not decode.call_args.args[0].parent.exists()
    assert _attempts(studio) == []
    assert [job["id"] for job in studio.get("/api/jobs").json()] == [live["id"]]


def test_a_browser_gone_before_its_take_is_queued_leaves_no_attempt_and_no_review(studio: TestClient):
    """A browser that goes away after upload gets no review it can no longer see."""
    request = studio.build_request("POST", "/api/jobs/review", **_upload())
    body = request.read()
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/jobs/review",
        "raw_path": b"/api/jobs/review",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"127.0.0.1:8765"), (b"content-type", request.headers["content-type"].encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8765),
    }
    with patch("voices.workflow.clone_voice.normalize_upload_audio", side_effect=decoder()):
        asyncio.run(studio.app(scope, receive, send))

    assert sent[0]["status"] == 400
    assert _attempts(studio) == []
    assert studio.get("/api/jobs").json() == []


DEAD_STUDIO = """
import os, sys
from pathlib import Path
from voices.edge.storage import StudioSpool
spool = StudioSpool.open(Path(sys.argv[1]))
(spool.root / "abandoned").mkdir()
(spool.root / "abandoned" / "upload").write_bytes(b"recording")
print(spool.root.name, flush=True)
os._exit(0)
"""


def test_restart_reclaims_a_dead_studios_files_but_never_a_live_ones(tmp_path: Path):
    parent = tmp_path / "spool"
    live = StudioSpool.open(parent)
    live_upload = live.root / "in-flight" / "upload"
    live_upload.parent.mkdir()
    live_upload.write_bytes(b"recording")
    dead = subprocess.run(
        [sys.executable, "-c", DEAD_STUDIO, str(parent)], check=True, capture_output=True, text=True
    ).stdout.strip()
    assert (parent / dead / "abandoned" / "upload").exists()

    restarted = StudioSpool.open(parent)
    try:
        assert not (parent / dead).exists()
        assert not (parent / f"{dead}.lock").exists()
        assert live_upload.exists()
    finally:
        restarted.close()
        live.close()
    assert list(parent.iterdir()) == []


def test_spool_parent_must_be_a_private_real_directory(tmp_path: Path):
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o755)
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(target, target_is_directory=True)

    for parent in (shared, tmp_path / "link"):
        with pytest.raises(PreviewStorageError, match="private directory"):
            StudioSpool.open(parent)
