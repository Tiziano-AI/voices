"""The DGX Spark service for a test, on the living lane's rig (`custody_lane_rig.py`): its places under the rig's base,
its parts from the rig.

The service runs its real start order. Its settle proves it is the unit's main process, alone in `C/service` of the
rig's made-up tree, by the environment and unit facts systemd would give it; then it takes the service lock (the rig
leaves it free) and settles what an earlier instance left. Then it checks this machine (an installed engine whose
interpreter is this one, every pinned checkpoint, the Studio's pages), builds the Studio and starts its lane, whose
workers are the rig's stand-in (`custody_worker.py`), placed in the tree by the rig's spawner, on the stand-in host.
Its listener is a test's script: :func:`studio` enters the app as the real listener would (the runner starts, and
stops when it ends) and hands the script a client. ``Service.said`` keeps every stage the service said, in order;
the rig's ``notified`` what it told systemd.
"""

import os
import signal
import sys
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from custody_lane_rig import FAST, WORKER, LaneRig, courtesy
from custody_tree import BOOT
from fakes.engine_installer import installed_engine
from fastapi import FastAPI
from fastapi.testclient import TestClient
from studio_app import BASE_URL, finished, submit
from worker_child import snapshot

from voices.catalog import SPARK
from voices.edge.local_admission import PublicOrigin
from voices.spark.custody.grant_store import GrantStore
from voices.spark.custody.settle import Kept, Refused, Settled, settle_after_stop
from voices.spark.custody.systemd import UnitFacts
from voices.spark.grant import GrantRecord, ServiceLock, new_grant
from voices.spark.places import SparkPlaces
from voices.spark.service import Listen, ServiceParts, run_service
from voices.spark.service_status import Stage
from voices.spark.slot_cli import Admit
from voices.spark.unit import SETTLE_WITHIN

Script = Callable[[TestClient], None]
DESIGN_ROW = {"voice_id": "spark_voice", "instruct": "A calm guide.", "text": "Hello.", "language": "English"}
INVOCATION = "0123456789abcdef0123456789abcdef"


def service_rig(base: Path) -> LaneRig:
    """A lane rig whose lock is free for the service, with this process alone in ``C/service``, as systemd starts
    the unit's main process."""
    rig = LaneRig(base)
    rig.lock.close()
    rig.tree.cgroup("service", os.getpid())
    rig.tree.process("self", "service")
    return rig


def places(rig: LaneRig) -> SparkPlaces:
    """Every place the service uses, under the rig's base: an installed engine whose interpreter is this Python, every
    pinned checkpoint, the Studio's pages, and the rig's stand-in worker with its plan as the engines module."""
    base = rig.plan_path.parent
    if not (base / "engine").exists():
        installed_engine(base / "engine")
        for role in SPARK.pins:
            snapshot(base, role)
        (base / "web").mkdir()
        (base / "web" / "index.html").write_text("<!doctype html><title>Voices</title>\n")
    found = SparkPlaces(
        library=base / "library", outputs=base / "outputs", state=rig.state.root, engine=base / "engine",
        hub=base / "hub", serve_py=rig.host.serve_py, slot_python=Path(sys.executable), notice=rig.host.notice,
        worker_main=WORKER, worker_engines=rig.plan_path, web_dist=base / "web",
    )  # fmt: skip
    rig.root = found.worker_root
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

    rig: LaneRig
    listen: Listen
    said: list[tuple[Stage, str]] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)
    outcome: list[object] = field(default_factory=list)
    _thread: threading.Thread | None = None

    def parts(self, **changes: Any) -> ServiceParts:
        rig = self.rig
        parts = ServiceParts(
            say=lambda stage, text: self.said.append((stage, text)), listen=self.listen, notify=rig.notify,
            run=rig.run, memory=rig.memory, kernel=rig.tree.kernel,
            environ={"SYSTEMD_EXEC_PID": str(os.getpid()), "INVOCATION_ID": INVOCATION},
            facts=lambda: UnitFacts(os.getpid(), None, INVOCATION), times=FAST, courtesy=courtesy(), exit=rig.exit,
            popen=rig.popen, which=lambda _name: "/usr/bin/ffmpeg", worker_stderr=rig.stderr.fileno(),
            spool_parent=rig.plan_path.parent / "spool",
        )  # fmt: skip
        return replace(parts, **changes)

    def run(
        self, *, where: SparkPlaces | None = None, public_origin: PublicOrigin | None = None, **changes: Any
    ) -> int:
        """Run the service on this thread until its listener returns."""
        where = where or places(self.rig)
        return run_service(where, self.parts(**changes), self.stop, public_origin)

    def start(self, **changes: Any) -> None:
        """Run the service on a thread; :meth:`join` returns its exit status or raises what it raised."""
        where = places(self.rig)
        parts = self.parts(**changes)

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


def record_grant(rig: LaneRig, *, boot: str = BOOT, pid: int = 4000) -> str:
    """A grant an earlier instance reserved and recorded, then left as a crash leaves it."""
    record = GrantRecord(new_grant(), datetime(2026, 12, 10, 13, tzinfo=UTC), boot, pid)
    assert isinstance(rig.host.cli().reserve(record.grant), Admit)
    lock = ServiceLock.try_take(rig.state)
    assert lock is not None
    try:
        GrantStore(rig.state, lock).write(record)
    finally:
        lock.close()
    return record.grant


def settle_after_the_stop(rig: LaneRig) -> Settled | Kept | Refused:
    """What systemd runs once the service is gone: the stop-time settle as the unit's control process, alone in
    ``C/.control``; a kill of a worker's cgroup ends its real process. Then the tree is ready for the next start."""
    tree, me = rig.tree, os.getpid()
    tree.on_kill = lambda branch: _end(rig.spawned) if branch.startswith("worker-") else None
    tree.cgroup("service")
    tree.cgroup(".control", me)
    tree.process("self", ".control")
    environ = {"SYSTEMD_EXEC_PID": str(me), "INVOCATION_ID": INVOCATION}
    try:
        return settle_after_stop(
            tree.kernel, rig.state, rig.host.cli(), within=SETTLE_WITHIN, environ=environ,
            facts=lambda: UnitFacts(None, me, INVOCATION),
        )  # fmt: skip
    finally:
        tree.on_kill = None
        tree.cgroup(".control")
        tree.cgroup("service", me)
        tree.process("self", "service")


def _end(pids: list[int]) -> None:
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def design(client: TestClient) -> dict[str, object]:
    """Design one voice through the service's job API and return the job once it ends."""
    return finished(client, submit(client, "design", {"rows": [DESIGN_ROW]}), timeout=30)
