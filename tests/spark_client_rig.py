"""A DGX Spark's command line against a real Voices service app on the fakes: no model, GPU host or audio device.

:class:`ServiceRig` serves ``create_edge_app`` on a free 127.0.0.1 port through the service's own loopback
listener, with a :class:`FakeEngine` behind a :class:`FakeLane` (the GPU lane's stand-in, whose behaviours report
waits or hold a job), its library, outputs and jobs under ``tmp_path``. :func:`as_spark` makes this process a DGX
Spark for the command line and points its client at that port; :func:`decoders` stands in for FFmpeg on both
homes. ``restart`` ends the service as its process's end would, then serves a new app on the same port and job
folder, as systemd restarts the service.
"""

import io
import json
import socket
import threading
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from fakes.engine import FakeEngine
from fakes.lane import FakeLane
from fastapi import FastAPI
from typer.testing import CliRunner

from voices import cli_spark
from voices.cli import app as cli_app
from voices.edge import job_routes
from voices.edge.app import create_edge_app
from voices.spark import places
from voices.spark.service import listen_on_loopback

runner = CliRunner()
LISTENER = "voices-listener"  # The name ``listen_on_loopback`` gives its server's thread.
PCM = (np.arange(16_000, dtype=np.int64) % 2000 - 1000).astype("<i2")  # One second at 16 kHz.


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wav_bytes(pcm: np.ndarray = PCM, rate: int = 16_000) -> bytes:
    """A mono 16-bit WAV of ``pcm``: what the bounded decoder writes and what a person's file holds here."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm.tobytes())
    return buffer.getvalue()


class ServiceRig:
    """The DGX Spark's service app served on loopback; ``engine`` and ``lane`` are the ones it runs jobs on. With
    ``mac`` it is a Mac's Studio instead: no lane, and it says it serves a Mac unless :func:`as_spark` says
    otherwise."""

    def __init__(
        self, tmp_path: Path, *, engine: FakeEngine | None = None, lane: FakeLane | None = None, mac: bool = False
    ) -> None:
        self.tmp_path = tmp_path
        self.library = (tmp_path / "spark" / "voices").resolve()
        self.outputs = (tmp_path / "spark" / "outputs").resolve()
        self.jobs = tmp_path / "spark" / "jobs"
        self.port = free_port()
        self.engine = engine or FakeEngine()
        self.lane = None if mac else lane or FakeLane()  # A Mac's Studio runs its engine in its own process.
        self.app: FastAPI | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._listeners: list[threading.Thread] = []

    def start(self) -> None:
        self.app = create_edge_app(
            library=self.library,
            out_dir=self.outputs,
            engine=self.engine,
            job_root=self.jobs,
            lane=self.lane,
            spool_parent=self.tmp_path / "spool",
        )
        self._stop = threading.Event()
        serving = threading.Event()
        before = set(threading.enumerate())
        stopping = self.lane.stop if self.lane is not None else lambda: None  # As the service stops its lane.
        self._thread = threading.Thread(
            target=listen_on_loopback, args=(self.app, self.port, self._stop, serving.set, stopping), daemon=True
        )
        self._thread.start()
        assert serving.wait(20), "the service never answered"
        started = set(threading.enumerate()) - before
        self._listeners = [thread for thread in started if thread.name == LISTENER]

    def stop(self) -> None:
        """End the service as its process's end would. The service's listener waits for nothing as it stops, so wait
        here for its server's thread to end and let go of the port; then end the old app's job runner too."""
        self._stop.set()
        for thread in (self._thread, *self._listeners):
            if thread is not None:
                thread.join(30)
                assert not thread.is_alive(), "the service did not stop"
        if self.app is not None:
            self.app.state.context.close()  # A repeat of a close the server's teardown began does nothing more.

    def restart(self, *, engine: FakeEngine | None = None, lane: FakeLane | None = None) -> None:
        """Stop, then serve a new app on the same port, library, outputs and jobs, as systemd's restart does."""
        self.stop()
        self.engine, self.lane = engine or self.engine, lane or FakeLane()
        self.start()

    def kept_jobs(self) -> list[dict[str, Any]]:
        """Every job the service keeps, as ``GET /api/jobs`` shows them."""
        with httpx.Client(base_url=f"http://127.0.0.1:{self.port}", trust_env=False, timeout=10) as client:
            return client.get("/api/jobs").json()


def as_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make this process a Mac to the command line and Studio routes, even when tests run on a Spark."""
    monkeypatch.setattr(cli_spark, "current_home", lambda: "mac")
    monkeypatch.setattr(job_routes, "current_home", lambda: "mac")


def as_spark(monkeypatch: pytest.MonkeyPatch, rig: ServiceRig) -> None:
    """Make this process a DGX Spark to the command line, its service the rig's, its library the service's."""
    monkeypatch.setattr(cli_spark, "current_home", lambda: "spark")
    monkeypatch.setattr(job_routes, "current_home", lambda: "spark")
    monkeypatch.setattr(places, "PORT", rig.port)
    monkeypatch.setenv("VOICES_LIBRARY", str(rig.library))


def decoders(monkeypatch: pytest.MonkeyPatch, pcm: np.ndarray = PCM) -> None:
    """Stand in for FFmpeg on both homes, decoding every clip to ``pcm``: the bounded upload decoder writes it as
    the WAV it would (at the rate asked), and the Mac's converter returns it as the floats it would."""

    def normalize(_source: Path, destination: Path, *, sample_rate: int, **_limits: object) -> float:
        destination.write_bytes(wav_bytes(pcm, sample_rate))
        return len(pcm) / sample_rate

    def convert(_source: Path, sample_rate: int = 24_000) -> np.ndarray:
        return pcm.astype(np.float32) / 32767.0

    for module in ("voices.workflow.transcribe_speech", "voices.workflow.clone_voice"):
        monkeypatch.setattr(f"{module}.normalize_upload_audio", normalize, raising=False)
    for module in ("voices.workflow.transcribe_speech", "voices.workflow.align_speech", "voices.workflow.clone_voice"):
        monkeypatch.setattr(f"{module}.convert_to_reference_audio", convert)


def invoke(*arguments: str, json_mode: bool = True) -> tuple[int, Any, str]:
    """Run one command in this process: its exit status, its JSON document (or stdout text) and its stderr."""
    wide = {"COLUMNS": "400"}  # A temporary folder's path fits one line, so two homes' lines compare.
    result = runner.invoke(cli_app, ["--json", *arguments] if json_mode else list(arguments), env=wide)
    out = json.loads(result.stdout) if json_mode and result.stdout.strip() else result.stdout
    return result.exit_code, out, result.stderr
