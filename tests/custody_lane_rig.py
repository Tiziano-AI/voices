"""One living DGX Spark lane for a custody test (`voices.spark.custody.lane`), on this Mac.

Its parts are real where custody's behaviour is the point: real worker children (`custody_worker.py`, speaking
protocol v1) started, ended and reaped by the lane's own launch, the stand-in DGX host (`fakes/slot_host`) answering
in this process, a private state folder with the service lock and grant record, and the host's handover notice. This
Mac has no cgroups, so the kernel's records come from a made-up tree (`custody_tree.Tree`): the spawner writes where
each worker is, and a kill of its cgroup empties it. Custody's clock runs in real time from 1000.0, and a test can
jump it ahead (:meth:`Clock.skip`) past a quiet period or a hold-off. A deliberate exit is recorded, stops the lane as
the process's death would, and ends the calling thread.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from custody_tree import BOOT, Tree
from fakes.slot_host import FakeSlotHost

from voices.domain.engine_contracts import Role
from voices.jobs.lane import Attempt
from voices.jobs.model import WaitCode
from voices.spark.custody.courtesy import Courtesy
from voices.spark.custody.custody import Custody, Held, Phase, Times
from voices.spark.custody.grant_store import GrantStore
from voices.spark.custody.lane import CustodyLane, guarded
from voices.spark.custody.launch import Launch
from voices.spark.custody.seam import Kernel
from voices.spark.custody.sentinel import NoticeReader
from voices.spark.grant import GrantRecord, ServiceLock, SparkState, new_grant, peek
from voices.spark.lane_setup import WorkerSetup
from voices.spark.memory import GIB, MemoryReading
from voices.spark.slot_cli import CommandResult, Runner, SlotCli
from voices.spark_worker import protocol

WORKER = Path(__file__).with_name("custody_worker.py")
FAST = Times(
    kill_every=0.01, release_every=0.2, release_soon=0.01, notice_every=0.01, notice_stale=2.0, status_every=0.02,
    quiet=60.0, hello_within=10.0, open_within=10.0, load_within=10.0, call_within=10.0, bind_every=0.05,
    bind_within=0.3, look=0.01,
)  # fmt: skip


def courtesy(*, holds: tuple[float, float] = (0.0, 0.0)) -> Courtesy:
    """Asks paced by the shortest draw, and no hold-off unless a test sets one."""
    return Courtesy(draw=lambda low, _high: low / 100, holds=holds)


class Died(SystemExit):
    """The service died on purpose; a SystemExit, so a lane thread that dies ends quietly."""


class Clock:
    """Custody's boot-time clock: real seconds from 1000.0, which a test can jump ahead."""

    def __init__(self) -> None:
        self._offset = 1000.0 - time.monotonic()

    def __call__(self) -> float:
        return time.monotonic() + self._offset

    def skip(self, seconds: float) -> None:
        self._offset += seconds


class FakeMemory:
    """The kernel's memory figures as a test sets them: plenty by default."""

    def __init__(self) -> None:
        self.total = 128 * GIB
        self.available = 100 * GIB
        self.oom_kills = 0

    def read(self) -> MemoryReading:
        return MemoryReading(self.total, self.available, self.oom_kills, 0)


class Reports:
    """What the lane told one job while it waited, in order."""

    def __init__(self) -> None:
        self.seen: list[tuple[WaitCode, str, str | None]] = []

    def __call__(self, _attempt: Attempt, code: WaitCode, text: str, holder: str | None) -> None:
        self.seen.append((code, text, holder))

    @property
    def codes(self) -> list[WaitCode]:
        return [code for code, _, _ in self.seen]


def attempt(*roles: Role, reports: Reports | None = None) -> Attempt:
    """One attempt at a stage needing ``roles`` (design by default)."""
    return Attempt("job-1", 0, os.urandom(8).hex(), frozenset(roles or ("design",)), reports or Reports())


def hold(custody: Custody, kernel: Kernel, phase: Phase = "asking") -> Held:
    """Hold a new grant in ``phase``, walking the phases before it, with a launch on ``kernel`` that never started."""
    record = GrantRecord(new_grant(), datetime(2026, 12, 10, tzinfo=UTC), BOOT, os.getpid())
    held = custody.begin(record, Launch(record.grant, kernel))
    assert held is not None
    order: list[Phase] = ["recording", "asking", "admitted", "bound", "open"]
    for before, after in zip(order, order[1 : order.index(phase) + 1], strict=False):
        assert custody.advance(record.grant, before, after)
    current = custody.held
    assert current is not None and current.phase == phase
    return current


def eventually(check: Callable[[], object], within: float = 10.0) -> None:
    deadline = time.monotonic() + within
    while not check():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.005)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with suppress(OSError), open(f"/proc/{pid}/stat") as stat:  # Linux: a zombie is not alive.
        return stat.read().split()[2] != "Z"
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout[:1] != "Z"


class LaneRig:
    """Everything one living lane is built from, under ``base``; :meth:`close` ends what a test left running."""

    def __init__(self, base: Path) -> None:
        self.tree = Tree(base)
        self.clock = Clock()
        self.tree.kernel.boottime = self.clock
        self.host = FakeSlotHost(base / "host")
        self.state = SparkState(base / "state")
        self.state.prepare()
        lock = ServiceLock.try_take(self.state)
        assert lock is not None
        self.lock = lock
        self.store = GrantStore(self.state, lock)
        self.memory = FakeMemory()
        self.root = base / "worker"
        self.log = base / "worker.log"
        self.plan_path = base / "plan.json"
        self.plan()
        self.stderr = (base / "worker-stderr.log").open("ab")
        self.setup = WorkerSetup(
            Path(sys.executable), self.root, base / "hub", lock.fileno(), main=WORKER, engines=self.plan_path,
            stderr=self.stderr.fileno(),
        )  # fmt: skip
        self.exits: list[str] = []
        self.notified: list[str] = []
        self.spawned: list[int] = []
        self.commands: list[tuple[str, float, float]] = []  # Each slot command: its operation, start and end.
        self.lanes: list[CustodyLane] = []

    def plan(self, **how: object) -> None:
        """How the next worker answers (see ``custody_worker.py``)."""
        plan = {"log": str(self.log), "protocol": protocol.__file__, **how}
        self.plan_path.write_text(json.dumps(plan))

    def notify(self, state: str) -> bool:
        """systemd's notify socket, as the custodian reaches it."""
        self.notified.append(state)
        return True

    def exit(self, reason: str) -> NoReturn:
        self.exits.append(reason)
        for lane in self.lanes:
            lane.stop()
        raise Died(reason)

    def run(self, argv: Sequence[str], timeout: float) -> CommandResult:
        words = list(argv)
        operation = "bind" if "--worker-pid" in words else words[words.index("gpu-slot") + 1]
        began = time.monotonic()
        try:
            return self.host.run(argv, timeout)
        finally:
            self.commands.append((operation, began, time.monotonic()))

    def popen(self, argv: list[str], **options: Any) -> subprocess.Popen[bytes]:
        """Start a worker, then write the kernel's records: its cgroup holds it, and a kill there ends it."""
        process = subprocess.Popen(argv, **options)
        branch = Path(argv[-1]).name
        self.tree.mortal.add(branch)
        self.tree.cgroup(branch, process.pid)
        self.tree.process(process.pid, branch)
        self.spawned.append(process.pid)
        return process

    def lane(
        self,
        *,
        times: Times = FAST,
        holds: tuple[float, float] = (0.0, 0.0),
        start: bool = True,
        run: Runner | None = None,
    ) -> CustodyLane:
        """A lane on the rig; ``run`` runs the host's command (in this process, timed in ``commands``, by default)."""
        cli = SlotCli(self.host.serve_py, Path(sys.executable), run=guarded(run or self.run, exit=self.exit))
        lane = CustodyLane(
            cli, self.store, self.state, self.setup, self.memory, self.tree.kernel, times=times,
            notices=NoticeReader(self.host.directory), courtesy=courtesy(holds=holds),
            notify=self.notify, exit=self.exit, popen=self.popen,
        )  # fmt: skip
        self.lanes.append(lane)
        if start:
            lane.start()
            eventually(lambda: lane.custody.closed() is None)  # The sentinel's first clean read.
        return lane

    def calls(self, *operations: str) -> list[str]:
        """The host's calls, by operation, in order (only ``operations`` when given)."""
        seen = [call["operation"] for call in self.host.calls()]
        return [seen_ for seen_ in seen if not operations or seen_ in operations]

    def grants(self, operation: str) -> list[str]:
        """The grant each call of ``operation`` named, in order."""
        calls = [call["args"] for call in self.host.calls() if call["operation"] == operation]
        return [args[args.index("--grant") + 1] for args in calls]

    def recorded(self) -> GrantRecord | None:
        return peek(self.state)

    def requests(self, pid: int | None = None) -> list[str]:
        """The requests the workers read, by op, in order (only worker ``pid``'s when given)."""
        if not self.log.exists():
            return []
        entries = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [e["op"] for e in entries if e["event"] == "request" and (pid is None or e["pid"] == pid)]

    def close(self) -> None:
        for lane in self.lanes:
            lane.stop()
        for pid in self.spawned:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.stderr.close()
        self.lock.close()


def when(condition: Callable[[], bool], action: Callable[[], object]) -> threading.Thread:
    """Run ``action`` on a helper thread as soon as ``condition`` holds."""

    def watch() -> None:
        eventually(condition)
        action()

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread
