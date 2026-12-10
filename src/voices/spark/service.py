"""The DGX Spark home's one service, ``voices serve``, which its systemd user unit runs.

It serves only as ``voices.service``'s main process, alone in its unit's ``service`` cgroup; anywhere else it refuses
and says how to start the service. It starts in this order and is ready only at the end: settle what an earlier
instance left (:func:`~voices.spark.custody.settle.settle_at_start`: prove where it runs, take the service lock, prove
nothing of that instance is left in the unit, never killing, and give back a grant it recorded); check that this
machine has what the service needs; build the Studio, whose runner finishes the library's and the outputs'
interrupted publications (one it must leave is shown, never a refusal) and recovers the job store; start the lane
(:class:`~voices.spark.custody.lane.CustodyLane`); listen on 127.0.0.1:8765 with the Studio and the job API. Once
the listener answers it tells systemd ``READY=1`` and ``serving``, and from then on the lane pings systemd's watchdog.
It never imports Torch or MLX. It listens on 127.0.0.1 whatever public origin it admits: the public hostname is a
tunnel on this machine, never a wider bind.

Each stage is said to systemd, whose status text ``voices service status`` reads, and to the journal. A refusal no
restart can cure exits :data:`~voices.domain.errors.EXIT_REFUSED`, which the unit does not retry; state or a grant it
cannot settle for now exits :data:`~voices.domain.errors.EXIT_RETRY`, and anything else that ends it uncalled-for
exits otherwise, custody it can no longer tell for certain with 70; systemd settles and restarts it after any of
those. A stop (SIGTERM or SIGINT) admits nothing new, closes the listener and exits 0 at once, without waiting for the
job under way or settling anything: the process's death is the cut-off, and the unit's ``ExecStopPost`` gives the
GPU back. ``docs/spark-service.md`` owns this.
"""

import errno
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, NoReturn

import uvicorn
from fastapi import FastAPI

from voices.domain.errors import (
    EXIT_OK,
    GrantRecordError,
    InvalidInputError,
    ServiceControlError,
    ServiceRefusedError,
    SparkStateUnavailableError,
    VoicesError,
)
from voices.edge.app import create_edge_app, studio_url
from voices.edge.local_admission import LISTEN_HOST, PublicOrigin, parse_public_origins
from voices.edge.service import StudioContext
from voices.spark.custody import systemd
from voices.spark.custody.courtesy import Courtesy
from voices.spark.custody.custodian import Notify
from voices.spark.custody.custody import Times
from voices.spark.custody.grant_store import GrantStore
from voices.spark.custody.lane import CustodyLane, guarded
from voices.spark.custody.launch import Popen
from voices.spark.custody.seam import Exit, Kernel, die
from voices.spark.custody.sentinel import NoticeReader
from voices.spark.custody.settle import Kept, Refused, settle_at_start
from voices.spark.custody.systemd import Facts, unit_facts
from voices.spark.grant import ServiceLock, SparkState, lasting
from voices.spark.lane_setup import WorkerSetup
from voices.spark.memory import Memory, MemoryProbe
from voices.spark.places import SparkPlaces, check
from voices.spark.service_status import Stage, status_line
from voices.spark.slot_cli import Runner, SlotCli, run_command
from voices.spark.unit import SETTLE_WITHIN
from voices.spark.worker_engine import WorkerEngine

EXIT_LISTENER_ENDED: Final = 1
SERVING_POLL: Final = 0.05  # How often the listener is checked for accepting, until it does.
SETTLING: Final = "Proving nothing of an earlier Voices service is left, and giving back any GPU grant it recorded."
STARTING: Final = "Checking this machine, then finishing interrupted saves and recovering the job queue."
STOPPED: Final = "Stopped. A job it was running runs again at the next start; the stop gives the GPU back."
LISTENER_ENDED: Final = "The Studio's listener ended by itself, so the service exits and systemd starts it again."
PORT_TAKEN: Final = "Another program, or another Voices service, holds that port; systemd tries again in a few seconds."
AGAIN: Final = "The service exits, and systemd starts it again in a few seconds."

Say = Callable[[Stage, str], None]
# Serve the app on the port until the event is set (True) or it ends by itself (False). Call the fourth once the
# listener accepts connections, and the fifth first when it stops.
Listen = Callable[[FastAPI, int, threading.Event, Callable[[], None], Callable[[], None]], bool]


@dataclass(frozen=True)
class ServiceParts:
    """What the service runs with: all real unless a test replaces a part. ``say`` tells each stage; ``listen``
    serves the app; ``notify`` reaches systemd (``READY=1``, the watchdog); ``run`` runs DGX's slot command;
    ``kernel``, ``environ`` and ``facts`` prove where it runs; the rest are the lane's."""

    say: Say
    listen: Listen
    notify: Notify = systemd.notify
    run: Runner = run_command
    memory: Memory = field(default_factory=MemoryProbe)
    kernel: Kernel = field(default_factory=Kernel)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    facts: Facts = unit_facts
    times: Times = field(default_factory=Times)
    courtesy: Courtesy | None = None
    exit: Exit = die
    popen: Popen = subprocess.Popen
    which: Callable[[str], str | None] = shutil.which
    worker_stderr: int | None = None
    spool_parent: Path | None = None
    settle_within: float = SETTLE_WITHIN


def run_service(
    places: SparkPlaces, parts: ServiceParts, stop: threading.Event, public_origin: PublicOrigin | None = None
) -> int:
    """Start in the order above and serve until ``stop`` is set; return the exit status once stopped. The Studio
    admits ``public_origin`` besides 127.0.0.1 and localhost, when given.

    Raise :class:`ServiceRefusedError` for what no restart can cure, and :class:`SparkStateUnavailableError` for
    state or a grant it cannot settle for now. What it started is left to the process's end, never waited for."""
    state = SparkState(places.state)
    cli = SlotCli(places.serve_py, places.slot_python, run=guarded(parts.run, exit=parts.exit))
    parts.say("settling", SETTLING)
    outcome = settle_at_start(
        parts.kernel, state, cli, within=parts.settle_within, environ=parts.environ, facts=parts.facts
    )
    if isinstance(outcome, Refused):
        raise _refused(parts, outcome.reason)
    if isinstance(outcome, Kept):
        raise _kept(parts, outcome)
    try:
        return _serve(places, parts, stop, state, outcome.lock, cli, public_origin)
    finally:
        outcome.lock.close()  # A worker still alive keeps it taken until the stop-time settle ends it.


def _serve(
    places: SparkPlaces,
    parts: ServiceParts,
    stop: threading.Event,
    state: SparkState,
    lock: ServiceLock,
    cli: SlotCli,
    public: PublicOrigin | None,
) -> int:
    parts.say("starting", STARTING)
    _check(places, parts)
    setup = WorkerSetup(places.python, places.worker_root, places.hub, lock.fileno(), main=places.worker_main,
                        engines=places.worker_engines, stderr=parts.worker_stderr)  # fmt: skip
    lane = CustodyLane(
        cli, GrantStore(state, lock), state, setup, parts.memory, parts.kernel, times=parts.times,
        notices=NoticeReader(places.notice.parent, places.notice.name), courtesy=parts.courtesy,
        notify=parts.notify, exit=parts.exit, popen=parts.popen,
    )  # fmt: skip
    app = create_edge_app(
        library=places.library, out_dir=places.outputs, engine=WorkerEngine(lane), job_root=places.jobs,
        web_dist=places.web_dist, spool_parent=parts.spool_parent, public_origin=public, lane=lane,
    )  # fmt: skip
    context: StudioContext = app.state.context
    through = "" if public is None else f" and through {public.origin}"
    serving = f"Serving the Studio and the job queue on {studio_url(places.port)}{through}."

    def ready() -> None:
        parts.say("serving", serving)
        try:
            parts.notify("READY=1")
        except (OSError, ValueError) as error:
            raise ServiceControlError(f"The service cannot tell systemd it is ready: {error}.") from error
        lane.ready()

    try:  # Nothing it started is waited for on the way out: the process's end is the cut-off.
        if stop.is_set():
            parts.say("stopping", STOPPED)
            return EXIT_OK
        lane.start()
        try:
            listened = parts.listen(app, places.port, stop, ready, lane.stop)
        except ServiceControlError as error:
            parts.say("stopping", str(error))
            raise
        if not listened:
            parts.say("stopping", LISTENER_ENDED)
            return EXIT_LISTENER_ENDED
        parts.say("stopping", STOPPED)
        return EXIT_OK
    finally:
        lane.stop()
        context.spool.close()


def _check(places: SparkPlaces, parts: ServiceParts) -> None:
    """Refuse (78) what this machine lacks; a check an I/O error kept from finishing exits 75."""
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


def _refused(parts: ServiceParts, text: str) -> ServiceRefusedError:
    parts.say("refused", text)
    return ServiceRefusedError(f"The Voices service cannot start, and a restart would not help: {text}")


def _kept(parts: ServiceParts, kept: Kept) -> VoicesError:
    """Not served: a refusal (78) for state that is unsafe or a record that does not read whole; a retryable exit
    for state it could not use for now, a grant it could not settle yet or an earlier process still holding on."""
    if kept.error is not None and _incurable(kept.error):
        return _refused(parts, kept.reason)
    why = kept.reason.rstrip(".") + "."
    if kept.grant is not None:
        why += f" GPU grant {kept.grant} stays recorded."
    parts.say("stopping", f"{why} {AGAIN}")
    return SparkStateUnavailableError(f"The Voices service cannot start for now, and a restart may help: {why}")


def _incurable(error: Exception) -> bool:
    """Whether the state or record error that kept a start from serving is one no restart cures: an unsafe folder or
    lock, or a record that does not read whole, unless a passing I/O error kept it from being read."""
    if isinstance(error, OSError):
        return lasting(error)
    if isinstance(error, SparkStateUnavailableError):
        return False
    cause = error.__cause__
    return not (isinstance(error, GrantRecordError) and isinstance(cause, OSError) and not lasting(cause))


def listen_on_loopback(
    app: FastAPI, port: int, stop: threading.Event, serving: Callable[[], None], stopping: Callable[[], None]
) -> bool:
    """Serve ``app`` on 127.0.0.1:``port``, never trusting forwarding headers, until ``stop`` is set (True) or the
    server ends by itself (False). ``serving`` runs once the bound socket accepts, after the app's lifespan started;
    ``stopping`` runs first at the end. Then the listener is told to close at once, and nothing is waited for: not
    open requests, not the app's lifespan's end, so not the job under way either."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((LISTEN_HOST, port))
    except OSError as error:
        listener.close()
        taken = f" {PORT_TAKEN}" if error.errno == errno.EADDRINUSE else ""
        raise ServiceControlError(f"Cannot listen on {studio_url(port)}: {error.strerror or error}.{taken}") from error
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", proxy_headers=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, name="voices-listener", daemon=True)
    thread.start()
    said = False
    try:
        while thread.is_alive() and not stop.wait(0.25 if said else SERVING_POLL):
            if not said and server.started:  # uvicorn sets it once its server accepts on the socket.
                said = True
                serving()
        return stop.is_set()
    finally:
        try:
            stopping()
        finally:  # uvicorn closes the socket first, then cuts open requests; nothing waits for them.
            server.should_exit = server.force_exit = True


class SystemdStatus:
    """Say each stage to the journal (stderr) and, under a unit that listens, to systemd as its status text."""

    def __init__(self, notify: Notify) -> None:
        self._notify = notify

    def __call__(self, stage: Stage, text: str) -> None:
        line = status_line(stage, text)
        print(line, file=sys.stderr, flush=True)
        with suppress(OSError, ValueError):  # The journal has it all.
            self._notify(f"STATUS={line}")


def serve(public_origin: Sequence[str] | None = None) -> NoReturn:
    """``voices serve``: run the service with everything real until SIGTERM or SIGINT, then end the process at once
    with its exit status; a refusal or a failure to start raises instead.

    ``public_origin`` is what ``--public-origin`` was given; a value the one parser refuses is a refusal (78), as a
    restart would read the same unit again."""

    def _exit_on_stop(_signum: int, _frame: object) -> None:
        os._exit(EXIT_OK)

    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, _exit_on_stop)
    notify = systemd.take_notify()
    parts = ServiceParts(say=SystemdStatus(notify), listen=listen_on_loopback, notify=notify)
    try:
        origin = parse_public_origins(public_origin)
    except InvalidInputError as error:
        raise _refused(parts, str(error)) from error
    status = run_service(SparkPlaces.default(), parts, stop, origin)
    for stream in (sys.stdout, sys.stderr):
        stream.flush()
    os._exit(status)  # Never wait for the job under way or the lane's threads: the stop-time settle follows.
