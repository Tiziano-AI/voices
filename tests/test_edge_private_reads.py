"""Private reads: admission before lookup on every /api route, and responses kept out of other sites and caches."""

from collections.abc import Iterator
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from helpers import seed_voice
from starlette.routing import Mount, Route
from studio_app import preview, studio_app

from voices.edge.local_admission import parse_public_origin

PRIVATE = {"cross-origin-resource-policy": "same-origin", "cache-control": "private, no-store"}
SAME_ORIGIN_MEDIA = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "audio"}
OUTPUT_PATH = "/api/outputs/deep_voice/20260408T120000Z__clip.wav"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    web_dist = tmp_path / "dist"
    web_dist.mkdir()
    (web_dist / "index.html").write_text("<!doctype html><title>Voices</title>", encoding="utf-8")
    seed_voice(tmp_path / "library", "deep_voice")
    app = studio_app(
        tmp_path,
        library=tmp_path / "library",
        out_dir=tmp_path / "outputs",
        web_dist=web_dist,
        public_origin=parse_public_origin("https://studio.example.com"),
        spool_parent=tmp_path / "spool",
    )
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        yield client


def _take_url(client: TestClient) -> str:
    """Preview one take of the seeded voice and return where it plays from."""
    return preview(client, "deep_voice")["audio_url"]


def _assert_private(response) -> None:
    for name, value in PRIVATE.items():
        assert response.headers[name] == value, name


def _lookups(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
    """Replace every private lookup so a refused request can prove none of them ran."""
    mocks = {
        name: MagicMock(name=name)
        for name in ("list_voice_summaries", "load_voice_detail", "reference_audio_bytes", "open_output_file")
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(f"voices.edge.app.{name}", mock)
    mocks["stage_audio"] = MagicMock(name="stage_audio")
    monkeypatch.setattr(client.app.state.context.runner, "stage_audio", mocks["stage_audio"])
    mocks["jobs"] = MagicMock(name="jobs")
    monkeypatch.setattr(client.app.state.context.runner, "jobs", mocks["jobs"])
    return mocks


PRIVATE_READS = [
    "/api/voices",
    "/api/voices/deep_voice",
    "/api/voices/deep_voice/reference-audio",
    "/api/jobs",
    "/api/jobs/0123456789abcdef0123456789abcdef/stages/0/audio",
    OUTPUT_PATH,
]


@pytest.mark.parametrize("path", PRIVATE_READS)
@pytest.mark.parametrize("site", ["cross-site", "same-site"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_reads_marked_from_another_site_are_refused_before_lookup(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str, site: str, method: str
):
    """Before, only mutations were checked: a cross-site media GET reached the library."""
    lookups = _lookups(client, monkeypatch)
    response = client.request(method, path, headers={"Sec-Fetch-Site": site, "Range": "bytes=0-99"})

    assert response.status_code == 403
    _assert_private(response)
    for mock in lookups.values():
        mock.assert_not_called()


@pytest.mark.parametrize("path", PRIVATE_READS)
def test_head_from_a_foreign_origin_is_refused_before_lookup(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
):
    lookups = _lookups(client, monkeypatch)
    response = client.head(path, headers={"Origin": "https://evil.example"})

    assert response.status_code == 403
    _assert_private(response)
    assert not any(mock.called for mock in lookups.values())


def test_same_origin_media_range_without_origin_is_served_privately(client: TestClient):
    response = client.get(_take_url(client), headers={**SAME_ORIGIN_MEDIA, "Range": "bytes=0-99"})

    assert response.status_code == 206
    assert len(response.content) == 100
    _assert_private(response)


@pytest.mark.parametrize("headers", [{"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate"}, {}])
def test_typed_urls_and_clients_without_browser_metadata_read_by_authority_alone(
    client: TestClient, headers: dict[str, str]
):
    response = client.get("/api/voices/deep_voice/reference-audio", headers=headers)

    assert response.status_code == 200
    assert response.content.startswith(b"RIFF")
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["content-disposition"] == 'attachment; filename="deep_voice-reference.wav"'
    _assert_private(response)


def test_reference_audio_response_uses_captured_bytes(client: TestClient):
    with patch("voices.edge.app.reference_audio_bytes", return_value=b"captured-reference") as capture:
        response = client.get("/api/voices/fixture_voice/reference-audio", headers=SAME_ORIGIN_MEDIA)

    assert response.content == b"captured-reference"
    assert capture.call_args.args[1] == "fixture_voice"


def test_private_errors_carry_private_headers_too(client: TestClient):
    response = client.get("/api/voices/missing_voice", headers={"Sec-Fetch-Site": "same-origin"})

    assert response.status_code == 404
    _assert_private(response)


def test_duplicate_fetch_metadata_is_refused(client: TestClient):
    response = client.get("/api/voices", headers=[("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "none")])

    assert response.status_code == 400
    assert response.json()["error_code"] == "RequestNotAdmitted"


def test_public_host_reads_follow_the_same_fetch_metadata_rule(client: TestClient):
    host = {"Host": "studio.example.com"}
    assert client.get("/api/voices", headers={**host, "Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert client.get("/api/voices", headers={**host, "Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_studio_shell_is_not_private_but_still_needs_this_listeners_authority(client: TestClient):
    """A link from another site may open the studio page; its data still comes only from same-origin calls."""
    navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    shell = client.get("/", headers=navigation)

    assert shell.status_code == 200
    assert "cross-origin-resource-policy" not in shell.headers
    assert client.get("/", headers={"Host": "evil.example:8765"}).status_code == 400


def test_every_route_but_the_page_bundle_is_under_api_so_its_answers_are_private(client: TestClient):
    """The listener marks answers private by path: a data route outside /api would leave without those headers."""
    app = cast(FastAPI, client.app)
    documented = app.openapi()["paths"]
    direct = [route.path for route in app.routes if isinstance(route, APIRoute | Route)]
    mounts = [(route.name, type(route.app).__name__) for route in app.routes if isinstance(route, Mount)]

    assert documented and all(path.startswith("/api/") for path in [*documented, *direct])
    assert mounts == [("studio", "StaticFiles")]
