"""Studio apps on temporary folders, and the job calls the edge tests make through them."""

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fakes.engine import FakeEngine
from fastapi import FastAPI
from fastapi.testclient import TestClient
from helpers import LONG_MOCK_AUDIO

from voices.edge.app import create_edge_app
from voices.store.library_store import encode_wav

BASE_URL = "http://127.0.0.1:8765"
ENDED = frozenset(("done", "failed", "cancelled"))


def studio_app(tmp_path: Path, engine: FakeEngine | None = None, **options: Any) -> FastAPI:
    """A Studio whose library, outputs and jobs live under ``tmp_path``; it runs jobs once entered."""
    options.setdefault("library", tmp_path / "voices")
    options.setdefault("out_dir", tmp_path / "outputs")
    options.setdefault("job_root", tmp_path / "jobs")
    return create_edge_app(engine=engine or FakeEngine(), **options)


def studio_client(
    tmp_path: Path, engine: FakeEngine | None = None, *, raise_server_exceptions: bool = True, **options: Any
) -> TestClient:
    """A client of :func:`studio_app`; enter it (``with``) so the Studio runs its jobs."""
    app = studio_app(tmp_path, engine, **options)
    return TestClient(app, base_url=BASE_URL, raise_server_exceptions=raise_server_exceptions)


def submit(client: TestClient, kind: str, request: dict[str, Any], key: str | None = None) -> dict[str, Any]:
    """Queue one job and return its view."""
    response = client.post(
        f"/api/jobs/{kind}", json={"client_key": key or f"{kind}-{time.monotonic_ns()}", "request": request}
    )
    assert response.status_code == 202, response.text
    return response.json()


def finished(client: TestClient, view: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    """Wait for a job to end and return its last view."""
    deadline = time.monotonic() + timeout
    while view["state"] not in ENDED:
        assert time.monotonic() < deadline, view
        response = client.get(f"/api/jobs/{view['id']}", params={"wait": 2, "revision": view["revision"]})
        assert response.status_code == 200, response.text
        view = response.json()
    return view


def run(client: TestClient, kind: str, request: dict[str, Any], key: str | None = None) -> dict[str, Any]:
    """Queue one job and wait for it to end."""
    return finished(client, submit(client, kind, request, key))


def preview(
    client: TestClient, *voice_ids: str, text: str = "Keep this performance.", **request: Any
) -> dict[str, Any]:
    """Run a preview of ``voice_ids`` and return its first take; every stage must succeed."""
    view = run(client, "preview", {"voice_ids": list(voice_ids or ("test_voice",)), "text": text, **request})
    assert view["state"] == "done", view
    return view["stages"][0]["clip"]


def decoder(seconds: float = 4.0) -> Callable[..., float]:
    """Stand in for the bounded upload decoder: write a short WAV where it would and report ``seconds``."""

    def decode(_source: Path, destination: Path, **_limits: object) -> float:
        destination.write_bytes(encode_wav(LONG_MOCK_AUDIO, 24_000))
        return seconds

    return decode


def review(client: TestClient, key: str = "review-1", **fields: str) -> dict[str, Any]:
    """Upload one take for review and return the job's view as queued."""
    data = {"client_key": key, "language": "English", **fields}
    response = client.post("/api/jobs/review", files={"audio": ("take.webm", b"RIFF" + b"\x00" * 64)}, data=data)
    assert response.status_code == 202, response.text
    return response.json()
