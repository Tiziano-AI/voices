"""The DGX Spark home's one service, ``voices serve``, which its systemd user unit runs.

It starts in this order, and listens only at the end: prepare the private state folder (an unsafe one is refused, never
repaired); take the service lock once every process of an earlier service, its worker included, has let it go; give back
a grant an earlier service recorded, however long the host answers ``wait``; check that this machine has what the
service needs; build the Studio, whose runner finishes the library's and the outputs' interrupted publications (one it
must leave is shown, never a refusal) and recovers the job store; then listen on 127.0.0.1:8765 with the Studio and the
job API, the runner on the lane, the lane's watchdog and quiet period. It never imports Torch or MLX. It listens on
127.0.0.1 whatever public origin it admits: the public hostname is a tunnel on this machine, never a wider bind.

Each stage is said to systemd, whose status text ``voices service status`` reads, and to the journal; ``serving``
only once the listener accepts. A refusal no restart can cure exits :data:`~voices.domain.errors.EXIT_REFUSED`,
which the unit does not retry; state it cannot use for now exits :data:`~voices.domain.errors.EXIT_RETRY`, and
anything else that ends it uncalled-for exits otherwise; systemd restarts it after either. A stop (SIGTERM or
SIGINT) puts the job in hand back in the queue, ends the worker, gives the grant back once if it can and exits 0;
the unit's ``ExecStopPost`` settles what is left. ``docs/spark-service.md`` owns this.
"""

import errno
import os
import random
import shutil
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable, MutableMapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import uvicorn
from fastapi import FastAPI

from voices.domain.errors import (
    EXIT_OK,
    GrantRecordError,
    InvalidInputError,
    ServiceControlError,
    ServiceRefusedError,
    SparkStateError,
    SparkStateUnavailableError,
    VoicesError,
)
from voices.edge.app import create_edge_app, studio_url
from voices.edge.local_admission import LISTEN_HOST, PublicOrigin, parse_public_origins
from voices.edge.service import StudioContext
from voices.spark.grant import LOCK_EVERY, Grants, ServiceLock, SparkState, lasting, linux_boot_id
from voices.spark.handover import NoticeFile
from voices.spark.lane import SlotLane
from voices.spark.lane_setup import LaneClock, LaneSettings, WorkerSetup
from voices.spark.memory import Memory, MemoryProbe
from voices.spark.places import SparkPlaces, check
from voices.spark.service_status import Stage, status_line
from voices.spark.slot_cli import Runner, SlotCli, run_command
from voices.spark.worker_engine import WorkerEngine

EXIT_LISTENER_ENDED: Final = 1
LISTEN_GRACE: Final = 3  # Seconds open requests get to finish once the service stops.
SERVING_POLL: Final = 0.05  # How often the listener is checked for accepting, until it does.
WAITING: Final = "Waiting for an earlier Voices service, and any speech engine it left, to end."
SETTLING: Final = "Giving back the GPU an earlier Voices service held, before anything else."
STARTING: Final = "Checking this machine, then finishing interrupted saves and recovering the job queue."
STOPPED: Final = "Stopped. A job it was running waits to run again at the next start."
LISTENER_ENDED: Final = "The Studio's listener ended by itself, so the service exits and systemd starts it again."
PORT_TAKEN: Final = "Another program, or another Voices service, holds that port; systemd tries again in a few seconds."
AGAIN: Final = "The service exits, and systemd starts it again in a few seconds."
# What stops a start: refused (78) when the state is unsafe or a record unreadable, unless a passing error caused it.
_CANNOT_START: Final = (SparkStateError, SparkStateUnavailableError, GrantRecordError)

Say = Callable[[Stage, str], None]
# Serve the app on the port until the event is set (True) or it ends by itself (False). Call the fourth once the
# listener accepts connections, and the fifth first when it stops.
Listen = Callable[[FastAPI, int, threading.Event, Callable[[], None], Callable[[], None]], bool]


@dataclass(frozen=True)
class ServiceParts:
    """What the service runs with: all real unless a test replaces a part. ``say`` tells each stage; ``listen``
    serves the app; ``run`` runs DGX's slot command; the rest are the lane's and the start's."""

    say: Say
    listen: Listen
    run: Runner = run_command
    memory: Memory = field(default_factory=MemoryProbe)
    clock: LaneClock | None = None
    settings: LaneSettings = field(default_factory=LaneSettings)
    jitter: Callable[[float, float], float] = random.uniform
    wall: Callable[[], float] = time.time
    boot_id: Callable[[], str] = linux_boot_id
    which: Callable[[str], str | None] = shutil.which
    worker_stderr: int | None = None
    lock_every: float = LOCK_EVERY
    spool_parent: Path | None = None


def run_service(
    places: SparkPlaces, parts: ServiceParts, stop: threading.Event, public_origin: PublicOrigin | None = None
) -> int:
    """Start in the order above and serve until ``stop`` is set; return the exit status once stopped. The Studio
    admits ``public_origin`` besides 127.0.0.1 and localhost, when given.

    Raise :class:`ServiceRefusedError` for what no restart can cure, and :class:`SparkStateUnavailableError` for
    state it cannot use for now."""
    state = SparkState(places.state)
    try:
        state.prepare()
        lock = ServiceLock.try_take(state)
        if lock is None:
            parts.say("waiting", WAITING)
            lock = ServiceLock.take(state, stop, every=parts.lock_every)
    except _CANNOT_START as error:
        raise _cannot_start(parts, error) from error
    if lock is None:
        return EXIT_OK
    try:
        cli = SlotCli(places.serve_py, places.slot_python, run=parts.run)
        setup = WorkerSetup(places.python, places.worker_root, places.hub, lock.fileno(), main=places.worker_main,
                            engines=places.worker_engines, stderr=parts.worker_stderr)  # fmt: skip
        try:
            lane = SlotLane(cli, Grants(state, lock, cli, boot_id=parts.boot_id), setup, parts.memory,
                            clock=parts.clock, settings=parts.settings, jitter=parts.jitter,
                            notices=NoticeFile(places.notice, wall=parts.wall))  # fmt: skip
        except _CANNOT_START as error:
            raise _cannot_start(parts, error) from error
        try:
            return _settle_then_serve(places, parts, stop, lane, public_origin)
        finally:
            lane.close()
    finally:
        lock.close()


def _settle_then_serve(
    places: SparkPlaces, parts: ServiceParts, stop: threading.Event, lane: SlotLane, public: PublicOrigin | None
) -> int:
    if lane.phase == "settling":
        parts.say("settling", SETTLING)
        try:
            if not lane.settle(stop, report=lambda text: parts.say("settling", text)):
                return EXIT_OK
        except _CANNOT_START as error:
            raise _cannot_start(parts, error) from error
    parts.say("starting", STARTING)
    try:
        missing = check(places, parts.which).refusals()
    except OSError as error:
        why = f"Cannot inspect the service's checkpoints or files: {error.strerror or error}."
        if not lasting(error):
            parts.say("stopping", f"{why} {AGAIN}")
            raise SparkStateUnavailableError(
                f"The Voices service cannot start for now, and a restart may help: {why}"
            ) from error
        raise _refused(parts, why) from error
    if missing:
        raise _refused(parts, " ".join(missing))
    app = create_edge_app(
        library=places.library, out_dir=places.outputs, engine=WorkerEngine(lane), job_root=places.jobs,
        web_dist=places.web_dist, spool_parent=parts.spool_parent, public_origin=public, lane=lane,
    )  # fmt: skip
    context: StudioContext = app.state.context
    through = "" if public is None else f" and through {public.origin}"
    serving = f"Serving the Studio and the job queue on {studio_url(places.port)}{through}."
    try:  # What building the app opened is closed on every way out, its lifespan run or not.
        if stop.is_set():
            parts.say("stopping", STOPPED)
            return EXIT_OK
        try:
            listened = parts.listen(app, places.port, stop, lambda: parts.say("serving", serving), context.runner.close)
        except ServiceControlError as error:
            parts.say("stopping", str(error))
            raise
        if not listened:
            parts.say("stopping", LISTENER_ENDED)
            return EXIT_LISTENER_ENDED
        parts.say("stopping", STOPPED)
        return EXIT_OK
    finally:
        context.close()


def _refused(parts: ServiceParts, text: str) -> ServiceRefusedError:
    parts.say("refused", text)
    return ServiceRefusedError(f"The Voices service cannot start, and a restart would not help: {text}")


def _cannot_start(parts: ServiceParts, error: VoicesError) -> VoicesError:
    """A refusal (78) for state that is unsafe or a record that does not read whole; a retryable exit for state it
    could not use for now, a record an I/O error kept from being read included."""
    cause = error.__cause__
    passing = isinstance(error, SparkStateUnavailableError) or (
        isinstance(error, GrantRecordError) and isinstance(cause, OSError) and not lasting(cause)
    )
    if not passing:
        return _refused(parts, str(error))
    parts.say("stopping", f"{error} {AGAIN}")
    return SparkStateUnavailableError(f"The Voices service cannot start for now, and a restart may help: {error}")


def listen_on_loopback(
    app: FastAPI, port: int, stop: threading.Event, serving: Callable[[], None], stopping: Callable[[], None]
) -> bool:
    """Serve ``app`` on 127.0.0.1:``port``, never trusting forwarding headers, until ``stop`` is set (True) or the
    server ends by itself (False). ``serving`` runs once the bound socket accepts, after the app's lifespan started;
    ``stopping`` runs first at the end, and open requests then get ``LISTEN_GRACE`` seconds."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((LISTEN_HOST, port))
    except OSError as error:
        listener.close()
        taken = f" {PORT_TAKEN}" if error.errno == errno.EADDRINUSE else ""
        raise ServiceControlError(f"Cannot listen on {studio_url(port)}: {error.strerror or error}.{taken}") from error
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", proxy_headers=False, timeout_graceful_shutdown=LISTEN_GRACE)
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, name="voices-listener")
    thread.start()
    said = False
    while thread.is_alive() and not stop.wait(0.25 if said else SERVING_POLL):
        if not said and server.started:  # uvicorn sets it once its server accepts on the socket.
            said = True
            serving()
    asked = stop.is_set()
    try:
        stopping()
    finally:
        server.should_exit = True
        thread.join()
        listener.close()
    return asked


class SystemdStatus:
    """Say each stage to the journal (stderr) and, under a unit that listens, to systemd as its status text."""

    def __init__(self, address: str | None) -> None:
        self._address = "\0" + address[1:] if address is not None and address.startswith("@") else address

    @classmethod
    def take(cls, environ: MutableMapping[str, str] = os.environ) -> "SystemdStatus":
        """Take systemd's notification socket out of the environment, so no child process inherits it."""
        return cls(environ.pop("NOTIFY_SOCKET", None) or None)

    def __call__(self, stage: Stage, text: str) -> None:
        line = status_line(stage, text)
        print(line, file=sys.stderr, flush=True)
        if self._address is None:
            return
        with suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:  # The journal has it all.
            sender.sendto(f"STATUS={line}".encode(), self._address)


def serve(public_origin: Sequence[str] | None = None) -> int:
    """``voices serve``: run the service with everything real until SIGTERM or SIGINT; return its exit status.

    ``public_origin`` is what ``--public-origin`` was given; a value the one parser refuses is a refusal (78), as a
    restart would read the same unit again."""
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda _signum, _frame: stop.set())
    parts = ServiceParts(say=SystemdStatus.take(), listen=listen_on_loopback)
    try:
        origin = parse_public_origins(public_origin)
    except InvalidInputError as error:
        raise _refused(parts, str(error)) from error
    return run_service(SparkPlaces.default(), parts, stop, origin)
