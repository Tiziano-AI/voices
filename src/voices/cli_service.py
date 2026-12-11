"""``voices serve``, ``voices service ...`` and ``voices release``: the DGX Spark home's service, and looking after it.

``serve`` is the service itself, run only by its systemd user unit. ``service`` installs that unit, starts, stops
and describes it, settles a GPU grant a stopped service left (``--after-stop`` is the unit's own settle after every
stop), and removes the unit. ``release`` asks the running service to let the GPU go. On the Mac each refuses and
names ``voices ui``, which runs the Studio itself. ``docs/spark-service.md`` owns the commands and their documents.
"""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Final

import typer

from voices.cli_json import context_from_typer, emit_json, run_cli_action
from voices.cli_support import PublicOriginOption, console
from voices.domain.errors import (
    EXIT_REFUSED,
    GrantUnsettledError,
    InvalidInputError,
    ServiceControlError,
    ServiceRunningError,
    UnsupportedHomeError,
    WrongHomeError,
)
from voices.edge.local_admission import parse_public_origins
from voices.home import current_home
from voices.spark import service
from voices.spark.client import ServiceClient
from voices.spark.custody.seam import Kernel
from voices.spark.custody.settle import RECOVER, Kept, Refused, Settled, settle_after_stop, settle_by_operator
from voices.spark.grant import LOCK, RECORD, ServiceLock, SparkState, peek, spark_missing
from voices.spark.places import PORT, SparkPlaces
from voices.spark.service_status import ServiceStatus, read_status, unit_file_obstruction
from voices.spark.slot_cli import SlotCli
from voices.spark.systemctl import UnitState, UserUnit
from voices.spark.unit import (
    SETTLE_WITHIN,
    UNIT,
    named_origin,
    unit_path,
    unit_text,
    voices_executable,
    write_unit,
)
from voices.store import durable

START_WITHIN: Final = 10.0  # How long `service start` watches for the service's Studio to answer.
WATCH_EVERY: Final = 0.25
_monotonic = time.monotonic  # The watch's clock and pause, which tests replace.
_sleep = time.sleep
_kernel: Callable[[], Kernel] = Kernel  # The service's place and the kernel's records of it, which tests replace.
_ENDED: Final = frozenset(("failed", "stopped", "restarting"))
_STOPPED_UNIT: Final = frozenset(("inactive", "failed"))
_JOURNAL: Final = f"`journalctl --user -u {UNIT}` says why."

service_app = typer.Typer(help="Install, start, stop and look after the Voices service of a DGX Spark.")


def register_service_commands(root: typer.Typer) -> None:
    """Register ``serve``, ``release`` and the ``service`` group."""
    root.add_typer(service_app, name="service")

    @root.command("serve")
    def serve(ctx: typer.Context, public_origin: PublicOriginOption = None) -> None:
        """Run this DGX Spark's Voices service here; its systemd unit runs it (see `voices service start`)."""
        context = context_from_typer(ctx)

        def run() -> None:
            try:
                _on_spark("serve")
            except (WrongHomeError, UnsupportedHomeError) as error:  # The unit would start on the same machine.
                raise type(error)(str(error), exit_code=EXIT_REFUSED) from None
            if context.json_output:
                raise InvalidInputError("JSON mode does not run the service; `voices --json service status` shows it.")
            service.serve(public_origin)

        run_cli_action(context, run)

    @root.command("release")
    def release(ctx: typer.Context) -> None:
        """Ask the running service to let the GPU go: an idle speech engine now, a busy one once its queue empties."""
        context = context_from_typer(ctx)

        def run() -> None:
            _on_spark("release")
            with ServiceClient() as client:
                view = client.release()
            if context.json_output:
                emit_json({"asked": True, "service": view.model_dump(mode="json")})
                return
            console.print(
                "Asked the Voices service to let the GPU go: an idle speech engine stops now, "
                "a busy one once the queue is empty."
            )

        run_cli_action(context, run)


@service_app.command("install")
def install(ctx: typer.Context, public_origin: PublicOriginOption = None) -> None:
    """Write voices.service for this user's systemd, naming this Voices install, and enable it.

    With --public-origin the Studio also admits that one https:// origin, whose tunnel on this machine forwards to
    127.0.0.1; installing again without it removes it."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service install")
        origin = parse_public_origins(public_origin)
        voices, path = voices_executable(), unit_path()
        if not voices.is_file():
            raise ServiceControlError(f"There is no `voices` command at {voices} for the unit to run.")
        if not path.is_file() and (obstruction := unit_file_obstruction(path)) is not None:
            raise ServiceControlError(f"{obstruction} Nothing was written.")  # Never opened: a FIFO would block.
        text = unit_text(voices, origin)
        unit = UserUnit()
        with _unit_guard(unit, action="installing"):
            before = _named_origin(path)
            write_unit(path, text)
            unit.act("daemon-reload")
            unit.act("enable")
        status = _status(unit)
        now = None if origin is None else origin.origin
        exec_start = f"{voices} serve" + ("" if now is None else f" --public-origin {now}")
        said = [f"Installed {UNIT} at {path}, running {exec_start}, and enabled it.", *_origin_change(before, now)]
        if status.unit is None or status.unit.active != "active":
            said.append("`voices service start` starts it.")
        fields: dict[str, object] = {"unit_file": str(path), "exec_start": exec_start, "public_origin": now}
        _report(context.json_output, {**fields, "previous_public_origin": before}, status, said)

    run_cli_action(context, run)


@service_app.command("start")
def start(ctx: typer.Context) -> None:
    """Clear a failed start, start the service, and wait for its Studio to answer; say what it does otherwise."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service start")
        unit = _installed()
        unit.prepare_start()
        try:
            unit.act("start")
        except ServiceControlError as error:
            try:
                found = _status(unit)
            except ServiceControlError:
                raise error from None
            if found.state in _ENDED:
                raise ServiceControlError(" ".join(found.lines()[:2])) from None
            raise
        _report(context.json_output, {}, _watch_start(unit), [])

    run_cli_action(context, run)


@service_app.command("stop")
def stop(ctx: typer.Context) -> None:
    """Stop the service, its speech engine with it; then systemd settles any GPU grant it left."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service stop")
        unit = _installed()
        unit.act("stop")
        _report(context.json_output, {}, _status(unit), [])

    run_cli_action(context, run)


@service_app.command("status")
def status(ctx: typer.Context) -> None:
    """Say what the service is doing, whether its Studio answers and whether it holds a GPU grant."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service status")
        found = _status(UserUnit())
        if context.json_output:
            emit_json(found.document())
            return
        _report(False, {}, found, [])

    run_cli_action(context, run)


@service_app.command("settle")
def settle(
    ctx: typer.Context,
    within: Annotated[
        float, typer.Option("--within", min=0.0, help="Seconds to keep asking while the DGX host answers wait.")
    ] = SETTLE_WITHIN,
    after_stop: Annotated[
        bool,
        typer.Option(
            "--after-stop",
            help="Run as the unit's own settle after every stop or crash (its ExecStopPost): end what is left of the "
            "service, prove it gone and give the GPU back.",
        ),
    ] = False,
) -> None:
    """Give back a GPU grant a stopped service left: refused while the service runs."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service settle")
        places = SparkPlaces.default()
        state, cli = SparkState(places.state), SlotCli(places.serve_py, places.slot_python)
        if after_stop:
            outcome = settle_after_stop(_kernel(), state, cli, within=within)
            if isinstance(outcome, Refused):
                raise ServiceControlError(f"`--after-stop` is {UNIT}'s own settle after a stop. {outcome.reason}")
        else:
            outcome = settle_by_operator(_kernel(), state, cli, within=within)
            if isinstance(outcome, Refused):
                raise ServiceRunningError(outcome.reason)
            if isinstance(outcome, Kept):
                raise GrantUnsettledError(_kept(outcome))
        if context.json_output:
            emit_json(_settle_document(outcome))
            return
        line = _settled(outcome) if isinstance(outcome, Settled) else _kept(outcome)
        console.print(line, markup=False, highlight=False, soft_wrap=True)

    run_cli_action(context, run)


def _settle_document(outcome: Settled | Kept) -> dict[str, object]:
    if isinstance(outcome, Kept):
        return {"outcome": "kept", "grant": outcome.grant, "reason": outcome.reason, "recover": RECOVER}
    named = "nothing_recorded" if outcome.grant is None else "released"
    return {"outcome": named, "grant": outcome.grant, "cleanup": outcome.cleanup}


def _settled(outcome: Settled) -> str:
    if outcome.grant is None:
        return "No GPU grant is recorded."
    left = "" if outcome.cleanup is None else f" Its record stays until {RECOVER} removes it: {outcome.cleanup}."
    return f"Gave the GPU back to the DGX host (grant {outcome.grant}).{left}"


def _kept(outcome: Kept) -> str:
    grant = "The GPU grant" if outcome.grant is None else f"The GPU grant {outcome.grant}"
    return f"{grant} stays recorded, because {outcome.reason}. Recover it with {RECOVER}."


@service_app.command("uninstall")
def uninstall(ctx: typer.Context) -> None:
    """Stop the service, disable it and remove its unit; refused while a GPU grant stays recorded."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service uninstall")
        path, unit = unit_path(), UserUnit()
        removed = path.is_file()
        obstruction = None if removed else unit_file_obstruction(path)
        if removed:
            unit.act("stop")  # Outside the service lock so ExecStopPost can take it and settle any recorded grant.
        with _unit_guard(unit, action="uninstalling", inspect_only=not removed, obstruction=obstruction) as shown:
            if removed:
                if shown.active == "failed":
                    unit.act("reset-failed")  # Clear failed state before disable unloads a stopped unit (systemd 255).
                unit.act("disable")
                path.unlink()
                unit.act("daemon-reload")
            elif (shown.load, shown.active) != ("not-found", "inactive"):
                raise ServiceControlError(
                    f"{obstruction or f'No unit file at {path}.'} Nothing was removed. "
                    f"Check `systemctl --user show {UNIT} -p FragmentPath -p ActiveState` for the unit it knows."
                )
        said = [f"Removed {UNIT} ({path})." if removed else f"No {UNIT} installation to remove."]
        _report(context.json_output, {"removed": removed, "unit_file": str(path)}, _status(unit), said)

    run_cli_action(context, run)


def _no_custody_files(state: SparkState) -> bool:
    if spark_missing(state):
        return True
    with state.directory() as folder:
        try:
            return durable.entry(folder, RECORD) is None and durable.entry(folder, LOCK) is None
        except OSError:
            return False  # Cannot prove absence; use the normal locked check.


@contextmanager
def _unit_guard(
    unit: UserUnit, *, action: str, inspect_only: bool = False, obstruction: str | None = None
) -> Iterator[UnitState]:
    """Verify custody under the lock before changing the unit; a read-only check need not create custody files."""
    state = SparkState(SparkPlaces.default().state)
    next_step = (
        f"Stop a running service with `voices service stop` before {action}."
        if unit_path().is_file()
        else f"Check `systemctl --user status {UNIT}` before {action}."
    )
    if obstruction:
        next_step = f"{obstruction} {next_step}"

    def stopped_unit() -> UnitState:
        shown = unit.show()
        if shown.active not in _STOPPED_UNIT:
            raise ServiceRunningError(f"{UNIT} is {shown.active}. {next_step}")
        return shown

    if inspect_only and _no_custody_files(state):
        shown = stopped_unit()
        if _no_custody_files(state):  # A writer could have taken the first lock while systemd answered.
            yield shown
            return
    state.prepare()
    lock = ServiceLock.try_take(state)
    if lock is None:
        raise ServiceRunningError(f"The service lock is held. {next_step}")
    try:
        shown = stopped_unit()
        recorded = peek(state)
        if recorded is not None:
            if action == "uninstalling":
                raise GrantUnsettledError(
                    f"A GPU grant ({recorded.grant}) is still recorded. Nothing was removed: "
                    "run `voices service settle` until it is given back, then uninstall again."
                    + (f" {obstruction}" if obstruction else "")
                )
            raise GrantUnsettledError(
                f"A GPU grant ({recorded.grant}) is still recorded, so {UNIT} stays as it is: `voices service "
                "settle` gives it back first; then install again."
            )
        yield shown
    finally:
        lock.close()


def _on_spark(command: str) -> None:
    if current_home() != "spark":
        raise WrongHomeError(
            f"`voices {command}` belongs to a DGX Spark, where a service serves the Studio. "
            "On this Mac, `voices ui` runs the Studio."
        )


def _installed() -> UserUnit:
    path = unit_path()
    if not path.is_file():
        raise ServiceControlError(
            unit_file_obstruction(path)
            or f"No unit file at {path}. Check `voices service status` "
            "before writing a unit with `voices service install`."
        )
    return UserUnit()


def _status(unit: UserUnit) -> ServiceStatus:
    return read_status(SparkPlaces.default(), unit)


def _named_origin(path: Path) -> str | None:
    """The public origin the unit installed at ``path`` names, before it is replaced."""
    try:
        return named_origin(path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError:
        return None


def _origin_change(before: str | None, now: str | None) -> list[str]:
    """Say what a new unit changes in what the Studio admits from its next start."""
    local = f"http://127.0.0.1:{PORT} and http://localhost:{PORT}"
    if before == now:
        return [] if now is None else [f"Its Studio admits {now} besides {local}."]
    if now is None:
        return [f"The unit no longer names the public origin {before}: from its next start the Studio admits only "
                f"{local}."]  # fmt: skip
    if before is None:
        return [f"From its next start the Studio also admits {now}, besides {local}; it still listens only on "
                "127.0.0.1."]  # fmt: skip
    return [f"From its next start the Studio admits {now} instead of {before}, besides {local}."]


def _watch_start(unit: UserUnit) -> ServiceStatus:
    """Watch a service just started until its Studio answers, so a command run next finds it. An end on the way,
    a restart included, is reported as it is; a Studio that has not answered by the end of the watch, whatever the
    service is doing meanwhile, is an error that says what it does."""
    deadline = _monotonic() + START_WITHIN
    while True:
        status = _status(unit)
        if status.state in _ENDED:
            raise ServiceControlError(" ".join(status.lines()[:2]))
        if status.unit is not None and status.unit.restarts is None:
            raise ServiceControlError(
                f"Could not confirm {UNIT} started without restarts: systemd did not report a valid restart count. "
                + " ".join(status.lines()[:2])
                + " The service may already hold a GPU grant. Check `voices service status`."
            )
        if status.unit is not None and status.unit.restarts != 0:
            raise ServiceControlError(
                f"{UNIT} ended since it was started, and systemd started it again. {status.lines()[0]} {_JOURNAL}"
            )
        if status.state == "serving" and status.unit is not None and status.unit.active == "active":
            return status
        if _monotonic() >= deadline:
            if status.state == "unknown" or status.listener.answering:
                raise ServiceControlError(
                    f"Could not confirm {UNIT} was active and serving within {START_WITHIN:g} s. "
                    + " ".join(status.lines()[:2])
                    + " Check `voices service status`."
                )
            raise ServiceControlError(
                f"{UNIT} started, but its Studio did not answer within {START_WITHIN:g} s. "
                + " ".join(status.lines()[:2])
                + " `voices service status` says when it does."
            )
        _sleep(WATCH_EVERY)


def _report(json_output: bool, fields: dict[str, object], status: ServiceStatus, said: list[str]) -> None:
    if json_output:
        emit_json({**fields, "status": status.document()})
        return
    for line in [*said, *status.lines()]:
        console.print(line, markup=False, highlight=False, soft_wrap=True)
