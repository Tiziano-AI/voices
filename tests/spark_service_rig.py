"""The DGX Spark service for a test, built on a lane rig: its places under ``tmp_path``, its parts from the rig.

The service runs its real start order on the rig's stand-in host, state folder, memory and clock, with real worker
children on the fake engines behind an engine environment whose interpreter is this one. Its listener is a test's
script: :func:`studio` enters the app as the real listener would (the runner starts, and stops when it ends) and
hands the script a client. ``Service.said`` keeps every stage the service told systemd, in order.
"""

import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from spark_lane_rig import BOOT, SETTINGS, Rig
from studio_app import BASE_URL, finished, submit
from worker_child import FAKE_ENGINES

from voices.edge.local_admission import PublicOrigin
from voices.spark.grant import Grants
from voices.spark.places import SparkPlaces
from voices.spark.service import Listen, ServiceParts, run_service
from voices.spark.service_status import Stage
from voices.spark.worker_process import MAIN

Script = Callable[[TestClient], None]
DESIGN_ROW = {"voice_id": "spark_voice", "instruct": "A calm guide.", "text": "Hello.", "language": "English"}


def places(rig: Rig) -> SparkPlaces:
    """Every place the service uses, under the rig's ``tmp_path``: the engine's interpreter is this Python."""
    tmp = rig.tmp_path
    python = tmp / "engine" / "bin" / "python"
    if not python.exists():
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        (tmp / "web").mkdir()
        (tmp / "web" / "index.html").write_text("<!doctype html><title>Voices</title>\n")
    found = SparkPlaces(
        library=tmp / "library", outputs=tmp / "outputs", state=rig.state.root, engine=tmp / "engine", hub=rig.hub,
        serve_py=rig.host.serve_py, slot_python=Path(sys.executable), notice=rig.host.notice, worker_main=MAIN,
        worker_engines=FAKE_ENGINES, web_dist=tmp / "web",
    )  # fmt: skip
    rig.root = found.worker_root  # The rig's plan and engine log follow the service's worker.
    return found


def studio(script: Script, seen: list[str] | None = None) -> Listen:
    """A listener that enters the app as the real one does, says it serves, runs ``script`` with a client, then
    stops."""

    def listen(
        app: FastAPI, _port: int, _stop: threading.Event, serving: Callable[[], None], _stopping: Callable[[], None]
    ) -> bool:
        if seen is not None:
            seen.append("listening")
        with TestClient(app, base_url=BASE_URL) as client:
            serving()
            script(client)
        return True

    return listen


@dataclass
class Service:
    """One service on a rig: build its parts, run it here or on a thread, and read what it said."""

    rig: Rig
    listen: Listen
    said: list[tuple[Stage, str]] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)
    outcome: list[object] = field(default_factory=list)
    _thread: threading.Thread | None = None

    def parts(self, **changes: Any) -> ServiceParts:
        parts = ServiceParts(
            say=lambda stage, text: self.said.append((stage, text)), listen=self.listen, run=self.rig.host.run,
            memory=self.rig.memory, clock=self.rig.clock, settings=SETTINGS, jitter=lambda _low, _high: 13.0,
            wall=lambda: self.rig.host.now, boot_id=lambda: BOOT, which=lambda _name: "/usr/bin/ffmpeg",
            worker_stderr=self.rig.stderr, lock_every=0.05, spool_parent=self.rig.tmp_path / "spool",
        )  # fmt: skip
        return replace(parts, **changes)

    def run(
        self, *, where: SparkPlaces | None = None, public_origin: PublicOrigin | None = None, **changes: Any
    ) -> int:
        """Run the service on this thread until its listener returns."""
        return run_service(where or places(self.rig), self.parts(**changes), self.stop, public_origin)

    def start(self, **changes: Any) -> None:
        """Run the service on a thread; :meth:`join` returns its exit status or raises what it raised."""
        where, parts = places(self.rig), self.parts(**changes)

        def run() -> None:
            try:
                self.outcome.append(run_service(where, parts, self.stop))
            except BaseException as error:
                self.outcome.append(error)

        self._thread = threading.Thread(target=run, name="voices-service", daemon=True)
        self._thread.start()

    def join(self, within: float = 60.0) -> int:
        assert self._thread is not None
        self._thread.join(within)
        assert not self._thread.is_alive(), f"the service is still running: {self.said}"
        (outcome,) = self.outcome
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, int)
        return outcome

    @property
    def stages(self) -> list[Stage]:
        return [stage for stage, _ in self.said]


def record_grant(rig: Rig) -> str:
    """A grant an earlier service recorded and left, as a crash leaves it."""
    lock = rig.take_lock()
    grant = Grants(rig.state, lock, rig.host.cli(), boot_id=lambda: BOOT).record().grant
    lock.close()
    rig.lock = None
    return grant


def design(client: TestClient) -> dict[str, object]:
    """Design one voice through the service's job API and return the job once it ends."""
    return finished(client, submit(client, "design", {"rows": [DESIGN_ROW]}), timeout=30)
