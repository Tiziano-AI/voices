"""What the DGX Spark's lane is built from: its settings, its clock, how it starts its worker, and its words.

The lane itself is :mod:`voices.spark.lane`. Everything here is fixed for one service: its cadences (an ask 10 to
20 seconds after any wait, a bind retried every 2 seconds for 10, a release retried every 10, or every quarter second
while the host reclaims the GPU or a studio waits for it), its quiet period, the bounds on a worker's requests, where
the worker lives and which checkpoints it loads by path, what its results record, and the sentences a person at the
Studio reads while a job waits.
"""

import os
import platform
import time
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from typing import Final, Literal, Protocol

from pydantic import JsonValue

from voices.catalog import SPARK, Catalogue
from voices.checkpoints import snapshot_folder
from voices.domain.engine_contracts import ModelPin, Role
from voices.domain.errors import MissingDependencyError
from voices.runtime_identity import ComputeRuntimeIdentity, RuntimeIdentity
from voices.spark.memory import HOST_FLOOR, gib
from voices.spark.slot_cli import SlotUncertain, Wait
from voices.spark.worker_process import ENGINES, MAIN, TERM_GRACE, WorkerProcess, spawn
from voices.spark.worker_root import TMP, prepare_root
from voices.spark_worker import protocol
from voices.spark_worker.protocol import Frame
from voices.store import durable

Loop = Literal["faster", "stock"]
ROLE_WORDS: Final[dict[Role, str]] = {
    "design": "voice design",
    "base": "speech",
    "asr": "speech recognition",
    "align": "word alignment",
}
# Cleared before each worker starts: what an earlier worker's attempts, references and temporary files left.
_LEFTOVERS: Final = (protocol.CALLS, protocol.REFS, TMP)


@dataclass(frozen=True, slots=True)
class LaneSettings:
    """The lane's cadences and bounds, in seconds."""

    ask_after: tuple[float, float] = (10.0, 20.0)  # After any wait or memory release, uniform, never growing.
    bind_every: float = 2.0  # A bind answered host_changing is sent again this often...
    bind_within: float = 10.0  # ...while the next would go within this long of the first.
    release_every: float = 10.0  # A release that is not confirmed is sent again this often...
    release_soon: float = 0.25  # ...or this often while a handover notice is live or another studio waits.
    quiet: float = 180.0  # An idle worker is kept this long after its last call: about what retaking the slot costs.
    status_every: float = 5.0  # The host's status is read this often while the worker idles or an ask is held off.
    hold_off: float = 35.0  # After stepping aside, no ask until that studio holds the slot or this has passed.
    notice_every: float = 1.0  # The watchdog reads the handover notice this often, in real time.
    open_within: float = 120.0  # Opening imports Torch and starts CUDA.
    load_within: float = 300.0
    call_within: float = 600.0
    stop_within: float = 10.0  # Ending a worker: SIGTERM, the grace, SIGKILL, the reap.
    watch_every: float = 0.1  # How often a worker request in flight looks for a cancel.
    memory_every: float = 1.0  # How often it reads the kernel's memory figures for pressure.


class Signal(Protocol):
    """What the lane waits on: a :class:`threading.Event`, or an attempt's cancel, which only its latch sets."""

    def is_set(self) -> bool: ...

    def wait(self, timeout: float | None = None) -> bool: ...


class LaneClock(Protocol):
    """The lane's monotonic time, and its one way to wait: until a signal is set or the seconds have passed."""

    def now(self) -> float: ...

    def wait(self, event: Signal, seconds: float) -> bool:
        """Wait up to ``seconds``; True when ``event`` is set."""
        ...


class MonotonicClock:
    """The service's clock: ``time.monotonic`` and real waits."""

    def now(self) -> float:
        return time.monotonic()

    def wait(self, event: Signal, seconds: float) -> bool:
        return event.wait(max(0.0, seconds))


@dataclass(frozen=True, slots=True)
class WorkerSetup:
    """How the lane starts its one worker, and where that worker finds the checkpoints it loads by path.

    ``python`` is the engine environment's interpreter, ``root`` the worker's private folder, ``hub`` the Hugging
    Face hub folder holding the pinned snapshots, ``lock_fd`` the service lock every worker holds while it lives.
    """

    python: Path
    root: Path
    hub: Path
    lock_fd: int
    catalogue: Catalogue = SPARK
    loop: Loop = "faster"
    main: Path = MAIN
    engines: Path = ENGINES
    stderr: int | None = None
    grace: float = TERM_GRACE

    def start(self) -> WorkerProcess:
        """Clear what an earlier worker left in the root, then start a worker behind its barrier."""
        prepare_root(self.root)
        root = durable.open_directory(self.root)
        try:
            for folder in _LEFTOVERS:
                _empty(root, folder)
        finally:
            os.close(root)
        return spawn(
            self.python, self.main, self.engines, self.root, self.lock_fd, stderr=self.stderr, grace=self.grace
        )

    def load(self, role: Role) -> Frame:
        """The ``load`` request for a role: its pinned checkpoint, read from its snapshot folder in the hub."""
        pin = self.catalogue.pins[role]
        snapshot = snapshot_folder(self.hub, pin)
        loop = self.loop if role in ("design", "base") else None
        frame: Frame = {"op": "load", "role": role, "model_id": pin.model_id, "revision": pin.revision, "loop": loop}
        return {**frame, "snapshot": os.path.normpath(snapshot.absolute())}


@dataclass(frozen=True, slots=True)
class WorkerIdentity:
    """An open worker as its ``hello`` and ``ready`` describe it: what each of its results records.

    ``runtime`` is the worker's interpreter, executable, source and packages on this host; ``engine`` the folder of
    the engine environment its interpreter belongs to; ``cuda`` Torch's CUDA version and the device it reported.
    """

    runtime: RuntimeIdentity
    engine: str
    cuda: dict[str, JsonValue]

    def result(self, call: str, pin: ModelPin, facts: Frame) -> RuntimeIdentity:
        """The runtime one call's result records: the worker's, with the checkpoint, CUDA and engine that made it,
        in the record the legacy DGX lane fills, and the call's facts (settings applied, what it saw) as controls."""
        compute = ComputeRuntimeIdentity(
            backend="dgx",
            invocation=call,
            model_id=pin.model_id,
            model_revision=pin.revision,
            image=self.engine,
            cuda=self.cuda,
            controls=dict(facts),
        )
        return self.runtime.model_copy(update={"compute": compute})


def worker_identity(hello: Frame, ready: Frame) -> WorkerIdentity:
    """Where a Spark result is made: the worker's ``hello`` and ``ready``, on this host."""
    try:
        voices_version = version("voices")
    except PackageNotFoundError as error:
        raise MissingDependencyError(f"Cannot establish the installed Voices version: {error}") from error
    runtime = RuntimeIdentity(
        python=hello["python"],
        executable=ready["executable"],
        platform=platform.platform(),
        voices_version=voices_version,
        source_sha256=ready["source_sha256"],
        source_scope="dgx-worker-source-at-execution",
        packages=ready["packages"],
    )
    engine = PurePosixPath(ready["executable"]).parent.parent.name  # <engine>/bin/python
    return WorkerIdentity(runtime, engine, {"cuda_compiled": ready["cuda"], "device": ready["device"]})


def _empty(root: int, name: str) -> None:
    folder = durable.open_directory(name, dir_fd=root)
    try:
        for child in sorted(os.listdir(folder)):
            if durable.is_directory(durable.entry(folder, child)):
                durable.remove_tree(folder, child)
            else:
                durable.unlink(folder, child)
    finally:
        os.close(folder)


# What a person reads while a job waits, and why one fails.

STARTING = "Starting the speech engine on the GPU."
STARTING_NEEDS = "starting the speech engine with its first model"
CANCELLED_WAITING = "The job was cancelled while it waited for the GPU."
CANCELLED_RUNNING = "The job was cancelled, so Voices stopped its speech engine."
REQUEUED = "The speech engine stopped before this job's turn, so the job waits for it to start again."
LEAVING = "The Voices service is stopping, so the job waits to run again once it is back."
TERMINATED = "The speech engine was stopped from outside Voices, so the job waits to run again."


def model(role: Role) -> str:
    return f"the {ROLE_WORDS[role]} model"


def loading(role: Role) -> str:
    return f"Loading {model(role)}."


def unsettled(answer: Wait | SlotUncertain | Exception | None) -> str:
    """Why the GPU from an earlier run is not given back yet, with the host's own words when it gave any."""
    if isinstance(answer, Exception):
        return f"Waiting until Voices can confirm that its speech engine stopped, then it gives the GPU back. {answer}"
    text = "Waiting for the DGX host to take back the GPU from an earlier run before Voices asks for it again."
    if isinstance(answer, Wait):
        return f"{text} The DGX host says: {answer.reason}"
    return text if answer is None else f"{text} {answer.reason}"


def slot_wait(answer: Wait | SlotUncertain, holder: str | None) -> str:
    """Why the host gave no GPU: its own words after a sentence a person can read without them."""
    if isinstance(answer, SlotUncertain):
        return f"Waiting: the DGX host gave no clear answer about its GPU, so Voices asks again soon. {answer.reason}"
    said = f"The DGX host says: {answer.reason}"
    if answer.code == "gpu_in_use":
        return f"Waiting for the GPU, which {holder or 'another program on this DGX Spark'} is using. {said}"
    if answer.code == "host_changing":
        return f"Waiting while the DGX Spark gets its GPU ready. {said}"
    return f"Waiting until the DGX host can tell who holds its GPU. {said}"


def refused(reason: str) -> str:
    return f"The DGX host refuses to lend Voices its GPU. It says: {reason}"


def memory_short(available: int, need: int, what: str) -> str:
    return (
        f"Waiting for memory: {gib(available)} is free, and {what} needs {gib(need)} "
        f"besides the {gib(HOST_FLOOR)} the host keeps free."
    )


def too_little_memory(total: int, need: int) -> str:
    return (
        f"This DGX Spark has {gib(total)} of memory, and this job's models need {gib(need)} besides the "
        f"{gib(HOST_FLOOR)} the host keeps free, so Voices cannot run it here."
    )


def pressured(why: str) -> str:
    return f"Voices stopped the speech engine because {why}; the job waits to run again."


def handed_over(reason: str) -> str:
    return (
        "The DGX Spark needs its GPU back for other work, so Voices stopped its speech engine and is giving the GPU "
        f"back; the job runs again once Voices has the GPU again. The DGX host says: {reason}"
    )


def notice_fault(notice: Path, why: str) -> str:
    return (
        f"Waiting: the DGX Spark's handover notice {notice} {why}, so Voices cannot tell whether the host wants its "
        "GPU back and sends nothing new to the GPU until the notice is fixed or removed."
    )


def stepping_aside(studio: str) -> str:
    return f"{studio} is waiting for the GPU, so Voices lets it go first; the job runs again after that."


def holding_off(studio: str, seconds: float) -> str:
    return (
        f"Voices let {studio} have the GPU first. This job asks for it again once {studio} has it, "
        f"or {seconds:g} s after Voices gave it back."
    )
