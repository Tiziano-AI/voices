"""One DGX Spark lane for a test: the stand-in host, its handover notice, a private state folder, the service lock,
real worker children on the fake engines, scripted memory and a clock that moves only by the lane's own waits.

The lane's cadences run on :class:`LaneClock`: each wait returns at once and adds its seconds, unless its event is
already set, so a test reads when each ask, bind and release went out by that clock; ``LaneClock.at`` does something
(publishes a notice, say) at the end of the first wait that reaches a given time. Workers, the watcher's polls, the
watchdog's notice reads and the turn still run in real time, and so do the waits of any thread a test names in
``LaneClock.real``. The lane reads the notice by the host's clock, which moves only when a test moves it.
"""

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fakes.slot_host import FakeSlotHost
from worker_child import FAKE_ENGINES, snapshot

from voices.domain.engine_contracts import ROLES, Role
from voices.domain.errors import VoicesError
from voices.jobs.lane import Attempt
from voices.jobs.model import WaitCode
from voices.spark.grant import Grants, ServiceLock, SparkState
from voices.spark.handover import NoticeFile
from voices.spark.lane import SlotLane
from voices.spark.lane_setup import LaneSettings, WorkerSetup
from voices.spark.memory import GIB, MemoryReading
from voices.spark.slot_cli import SlotCli
from voices.spark.worker_process import MAIN

BOOT = "0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
# No quiet period unless a test sets one: an idle worker goes at once. The watchdog reads the notice every 20 ms.
SETTINGS = LaneSettings(stop_within=5.0, watch_every=0.02, memory_every=0.05, quiet=0.0, notice_every=0.02)


class FakeMemory:
    """The kernel's figures as a test sets them: plenty by default. ``reads`` counts every read."""

    def __init__(self, *, total: int = 128 * GIB, available: int = 100 * GIB) -> None:
        self.total = total
        self.available = available
        self.oom_kills = 0
        self.swapped_out = 0
        self.reads = 0
        self._lock = threading.Lock()

    def read(self) -> MemoryReading:
        with self._lock:
            self.reads += 1
            return MemoryReading(self.total, self.available, self.oom_kills, self.swapped_out)


class LaneClock:
    """Monotonic seconds that move only when a wait does not end early; every wait is on the record."""

    def __init__(self, start: float = 1000.0) -> None:
        self.time = start
        self.waits: list[tuple[str, float]] = []
        self.real: set[str] = set()  # Threads whose waits block in real time, ended early by their event.
        self._lock = threading.Lock()
        self._due: list[tuple[float, Callable[[], None]]] = []

    def now(self) -> float:
        with self._lock:
            return self.time

    def wait(self, event: threading.Event, seconds: float) -> bool:
        name = threading.current_thread().name
        with self._lock:
            self.waits.append((name, seconds))
            if event.is_set():
                return True
        if name in self.real and event.wait(seconds):
            return True
        with self._lock:
            self.time += max(0.0, seconds)
            due = [action for when, action in self._due if when <= self.time]
            self._due = [(when, action) for when, action in self._due if when > self.time]
        for action in due:
            action()
        return event.is_set()

    def at(self, when: float, action: Callable[[], None]) -> None:
        """Run ``action`` once, at the end of the first wait that brings the clock to ``when``."""
        with self._lock:
            self._due.append((when, action))

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.time += seconds


@dataclass
class Reports:
    """What the lane told the job, in order."""

    seen: list[tuple[WaitCode, str, str | None]] = field(default_factory=list)

    def __call__(self, _attempt: Attempt, code: WaitCode, text: str, holder: str | None) -> None:
        self.seen.append((code, text, holder))

    @property
    def codes(self) -> list[WaitCode]:
        return [code for code, _, _ in self.seen]


def attempt(*roles: Role, reports: Reports | None = None) -> Attempt:
    """One dispatch of a stage needing ``roles`` (design by default)."""
    chosen = frozenset(roles or ("design",))
    return Attempt("job-1", 0, os.urandom(8).hex(), chosen, threading.Event(), reports or Reports())


class Rig:
    """Everything one lane is built from, under ``tmp_path``; :meth:`close` ends what the test left running."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.host = FakeSlotHost(tmp_path / "host")
        self.state = SparkState(tmp_path / "state")
        self.state.prepare()
        self.root = tmp_path / "worker"
        self.hub = tmp_path / "hub"
        for role in ROLES:
            snapshot(tmp_path, role)
        self.memory = FakeMemory()
        self.clock = LaneClock()
        self.asks_after: list[tuple[float, float]] = []
        self._stderr = (tmp_path / "worker-stderr.log").open("ab")
        self.lock: ServiceLock | None = None
        self.lanes: list[SlotLane] = []

    @property
    def stderr(self) -> int:
        """Where the rig's workers write their stderr: ``worker-stderr.log``."""
        return self._stderr.fileno()

    def take_lock(self) -> ServiceLock:
        lock = ServiceLock.try_take(self.state)
        assert lock is not None, "the service lock is taken"
        self.lock = lock
        return lock

    def grants(self, cli: SlotCli | None = None) -> Grants:
        lock = self.lock or self.take_lock()
        return Grants(self.state, lock, cli or self.host.cli(), boot_id=lambda: BOOT, sleep=lambda _seconds: None)

    def setup(self, *, grace: float = 0.3, main: Path = MAIN) -> WorkerSetup:
        assert self.lock is not None
        stderr = self._stderr.fileno()
        return WorkerSetup(Path(sys.executable), self.root, self.hub, self.lock.fileno(), main=main,
                           engines=FAKE_ENGINES, stderr=stderr, grace=grace)  # fmt: skip

    def notices(self) -> NoticeFile:
        """The host's handover notice, dated by the host's clock."""
        return NoticeFile(self.host.notice, wall=lambda: self.host.now)

    def lane(
        self,
        *,
        cli: SlotCli | None = None,
        settings: LaneSettings = SETTINGS,
        ask_after: float = 13.0,
        grace: float = 0.3,
        main: Path = MAIN,
    ) -> SlotLane:
        """A lane whose next ask after a wait comes ``ask_after`` seconds later; each draw's bounds are recorded.
        ``grace`` is how long its workers get between SIGTERM and SIGKILL; ``main`` is the worker's program."""
        cli = cli or self.host.cli()

        def jitter(low: float, high: float) -> float:
            self.asks_after.append((low, high))
            return ask_after

        grants, setup = self.grants(cli), self.setup(grace=grace, main=main)
        lane = SlotLane(cli, grants, setup, self.memory, clock=self.clock, settings=settings, jitter=jitter,
                        notices=self.notices())  # fmt: skip
        self.lanes.append(lane)
        return lane

    def grant(self) -> str:
        """The grant recorded now."""
        return json.loads((self.state.spark / "grant.json").read_text())["grant"]

    def worker_pids(self) -> list[int]:
        """Every worker bound so far, in order."""
        return [int(call["args"][call["args"].index("--worker-pid") + 1]) for call in self.calls("bind")]

    def plan(self, **plan: Any) -> None:
        """What the fake engine of the next worker does (see ``fakes/fake_engines.py``)."""
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "fake-engine.json").write_text(json.dumps(plan))

    def engine_events(self) -> list[dict[str, Any]]:
        log = self.root / "fake-engine.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def on_call(self, hook: Callable[[dict[str, Any]], None]) -> None:
        """Run ``hook`` after each host call, after whatever already runs there."""
        previous = self.host.after_call

        def both(call: dict[str, Any]) -> None:
            if previous is not None:
                previous(call)
            hook(call)

        self.host.after_call = both

    def calls(self, *operations: str) -> list[dict[str, Any]]:
        return [call for call in self.host.calls() if not operations or call["operation"] in operations]

    def recorded(self) -> bool:
        return (self.state.spark / "grant.json").exists()

    def close(self) -> None:
        for lane in self.lanes:
            with suppress(VoicesError):
                lane.close()
        if self.lock is not None:
            self.lock.close()
        self._stderr.close()


def when(check: Callable[[], bool], then: Callable[[], None], within: float = 10.0) -> threading.Thread:
    """Run ``then`` on another thread as soon as ``check`` holds, polled in real time."""

    def watch() -> None:
        eventually(check, within)
        then()

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


def eventually(check: Callable[[], bool], within: float = 10.0) -> None:
    """Wait in real time for what another thread (the lane's keeper) does."""
    deadline = time.monotonic() + within
    while not check():
        assert time.monotonic() < deadline, "the lane's keeper did not get there"
        time.sleep(0.01)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def watch_releases(rig: Rig) -> list[list[int]]:
    """At each release the host answers, the pids of fake-engine workers still alive; each entry must be empty."""
    seen: list[list[int]] = []
    started: list[int] = []

    def after(call: dict[str, Any]) -> None:
        if call["operation"] == "bind":
            started.append(int(call["args"][call["args"].index("--worker-pid") + 1]))
        if call["operation"] == "release":
            seen.append([pid for pid in started if alive(pid)])

    rig.host.after_call = after
    return seen
