"""``voices serve``, ``voices service ...`` and ``voices release``: the DGX Spark home's service, and looking after it.

``serve`` runs the service in this process, as its systemd user unit does. ``service`` installs that unit, starts,
stops and describes it, settles a GPU grant a stopped service left, and removes the unit. ``release`` asks the
running service to let the GPU go. On the Mac each refuses and names ``voices ui``, which runs the Studio itself.
``docs/spark-service.md`` owns the commands and their documents.
"""

import time
from typing import Annotated, Final

import typer

from voices.cli_json import context_from_typer, emit_json, run_cli_action
from voices.cli_support import console
from voices.domain.errors import (
    GrantUnsettledError,
    InvalidInputError,
    ServiceControlError,
    ServiceRunningError,
    WrongHomeError,
)
from voices.home import current_home
from voices.spark import service
from voices.spark.client import ServiceClient
from voices.spark.grant import SparkState, peek, settle_after_stop
from voices.spark.places import SparkPlaces
from voices.spark.service_status import ServiceStatus, read_status
from voices.spark.slot_cli import SlotCli, SlotUncertain, Wait
from voices.spark.systemctl import UserUnit
from voices.spark.unit import SETTLE_WITHIN, UNIT, unit_path, unit_text, voices_executable, write_unit

START_WITHIN: Final = 10.0  # How long `service start` watches the service before it reports what it does.
_SETTLED: Final = frozenset(("waiting", "settling", "serving", "failed", "stopped"))

service_app = typer.Typer(help="Install, start, stop and look after the Voices service of a DGX Spark.")


def register_service_commands(root: typer.Typer) -> None:
    """Register ``serve``, ``release`` and the ``service`` group."""
    root.add_typer(service_app, name="service")

    @root.command("serve")
    def serve(ctx: typer.Context) -> None:
        """Run this DGX Spark's Voices service here; its systemd unit runs it (see `voices service start`)."""
        context = context_from_typer(ctx)

        def run() -> None:
            _on_spark("serve")
            if context.json_output:
                raise InvalidInputError("JSON mode does not run the service; `voices --json service status` shows it.")
            raise SystemExit(service.serve())

        run_cli_action(context, run)

    @root.command("release")
    def release(ctx: typer.Context) -> None:
        """Ask the running service to let the GPU go: an idle speech engine now, a busy one once its queue empties."""
        context = context_from_typer(ctx)

        def run() -> None:
            _on_spark("release")
            view = ServiceClient().release()
            if context.json_output:
                emit_json({"asked": True, "service": view.model_dump(mode="json")})
                return
            console.print(
                "Asked the Voices service to let the GPU go: an idle speech engine stops now, "
                "a busy one once the queue is empty."
            )

        run_cli_action(context, run)


@service_app.command("install")
def install(ctx: typer.Context) -> None:
    """Write voices.service for this user's systemd, naming this Voices install, and enable it."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service install")
        voices, path = voices_executable(), unit_path()
        if not voices.is_file():
            raise ServiceControlError(f"There is no `voices` command at {voices} for the unit to run.")
        write_unit(path, unit_text(voices))
        unit = UserUnit()
        unit.act("daemon-reload")
        unit.act("enable")
        status = _status(unit)
        said = [
            f"Installed {UNIT} at {path}, running {voices} serve, and enabled it.",
            "`voices service start` starts it.",
        ]
        _report(context.json_output, {"unit_file": str(path), "exec_start": f"{voices} serve"}, status, said)

    run_cli_action(context, run)


@service_app.command("start")
def start(ctx: typer.Context) -> None:
    """Clear a failed start, start the service, and say what it does: settling, waiting or serving."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service start")
        unit = _installed()
        unit.act("reset-failed")
        unit.act("start")
        deadline = time.monotonic() + START_WITHIN
        status = _status(unit)
        while status.state not in _SETTLED and time.monotonic() < deadline:
            time.sleep(0.25)
            status = _status(unit)
        if status.state in ("failed", "stopped"):
            raise ServiceControlError(" ".join(status.lines()[:2]))
        _report(context.json_output, {}, status, [])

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
) -> None:
    """Give back a GPU grant a stopped service left: refused while the service, or its speech engine, still runs."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service settle")
        places = SparkPlaces.default()
        outcome, answer = settle_after_stop(
            SparkState(places.state), SlotCli(places.serve_py, places.slot_python), within
        )
        if outcome == "lock_held":
            raise ServiceRunningError(
                "The Voices service, or a speech engine it left, still runs and gives its GPU grant back itself. "
                "`voices service stop` stops it."
            )
        if outcome == "kept":
            reason = f" The DGX host says: {answer.reason}" if isinstance(answer, Wait | SlotUncertain) else ""
            raise GrantUnsettledError(
                "The DGX host has not confirmed the GPU is back, so the grant stays recorded for the next start "
                f"or another `voices service settle`.{reason}"
            )
        grant = None if answer is None else answer.grant
        if context.json_output:
            emit_json({"outcome": outcome, "grant": grant})
            return
        released = f"Gave the GPU back to the DGX host (grant {grant})."
        console.print(released if outcome == "released" else "No GPU grant is recorded.")

    run_cli_action(context, run)


@service_app.command("uninstall")
def uninstall(ctx: typer.Context) -> None:
    """Stop the service, disable it and remove its unit; refused while a GPU grant stays recorded."""
    context = context_from_typer(ctx)

    def run() -> None:
        _on_spark("service uninstall")
        path, unit = unit_path(), UserUnit()
        removed = path.is_file()
        if removed:
            unit.act("stop")
            if peek(SparkState(SparkPlaces.default().state)) is not None:
                raise GrantUnsettledError(
                    f"{UNIT} is stopped but a GPU grant is still recorded, so it stays installed: run "
                    "`voices service settle` until it is given back, then uninstall again."
                )
            unit.act("disable")
            unit.act("reset-failed")  # While systemd still has the unit: a failed one would linger after.
            path.unlink()
            unit.act("daemon-reload")
        said = [f"Removed {UNIT} ({path})." if removed else f"{UNIT} was not installed."]
        _report(context.json_output, {"removed": removed, "unit_file": str(path)}, _status(unit), said)

    run_cli_action(context, run)


def _on_spark(command: str) -> None:
    if current_home() != "spark":
        raise WrongHomeError(
            f"`voices {command}` belongs to a DGX Spark, where a service serves the Studio. "
            "On this Mac, `voices ui` runs the Studio."
        )


def _installed() -> UserUnit:
    if not unit_path().is_file():
        raise ServiceControlError(f"{UNIT} is not installed; `voices service install` installs it.")
    return UserUnit()


def _status(unit: UserUnit) -> ServiceStatus:
    return read_status(SparkPlaces.default(), unit)


def _report(json_output: bool, fields: dict[str, object], status: ServiceStatus, said: list[str]) -> None:
    if json_output:
        emit_json({**fields, "status": status.document()})
        return
    for line in [*said, *status.lines()]:
        console.print(line, markup=False, highlight=False, soft_wrap=True)
