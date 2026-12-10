"""``voices serve``, ``voices service ...`` and ``voices release``: the DGX Spark home's service, and looking after it.

``serve`` runs the service in this process, as its systemd user unit does. ``service`` installs that unit, starts,
stops and describes it, settles a GPU grant a stopped service left, and removes the unit. ``release`` asks the
running service to let the GPU go. On the Mac each refuses and names ``voices ui``, which runs the Studio itself.
``docs/spark-service.md`` owns the commands and their documents.
"""

import time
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
from voices.spark.grant import SparkState, peek, settle_after_stop
from voices.spark.places import PORT, SparkPlaces
from voices.spark.service_status import ServiceStatus, read_status
from voices.spark.slot_cli import SlotCli, SlotUncertain, Wait
from voices.spark.systemctl import UserUnit
from voices.spark.unit import (
    SETTLE_WITHIN,
    UNIT,
    named_origin,
    unit_path,
    unit_text,
    voices_executable,
    write_unit,
)

START_WITHIN: Final = 10.0  # How long `service start` watches for the service's Studio to answer.
WATCH_EVERY: Final = 0.25
_monotonic = time.monotonic  # The watch's clock and pause, which tests replace.
_sleep = time.sleep
_ENDED: Final = frozenset(("failed", "stopped", "restarting"))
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
            raise SystemExit(service.serve(public_origin))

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
        text = unit_text(voices, origin)
        before = _named_origin(path)
        write_unit(path, text)
        unit = UserUnit()
        unit.act("daemon-reload")
        unit.act("enable")
        status = _status(unit)
        now = None if origin is None else origin.origin
        exec_start = f"{voices} serve" + ("" if now is None else f" --public-origin {now}")
        said = [f"Installed {UNIT} at {path}, running {exec_start}, and enabled it.", *_origin_change(before, now)]
        if status.unit is None or status.unit.active != "active":
            said.append("`voices service start` starts it.")
        elif before != now:
            said.append(
                "The running service keeps what it was started with: `voices service stop`, then "
                "`voices service start`, applies this."
            )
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
        unit.act("reset-failed")
        restarts = unit.show().restarts
        unit.act("start")
        _report(context.json_output, {}, _watch_start(unit, restarts), [])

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


def _watch_start(unit: UserUnit, restarts: int) -> ServiceStatus:
    """Watch a service just started until its Studio answers, so a command run next finds it. An end on the way,
    a restart included, is reported as it is; a Studio that has not answered by the end of the watch, whatever the
    service is doing meanwhile, is an error that says what it does."""
    deadline = _monotonic() + START_WITHIN
    while True:
        status = _status(unit)
        if status.state == "serving":
            return status
        if status.state in _ENDED:
            raise ServiceControlError(" ".join(status.lines()[:2]))
        if status.unit is not None and status.unit.restarts > restarts:
            raise ServiceControlError(
                f"{UNIT} ended since it was started, and systemd started it again. {status.lines()[0]} {_JOURNAL}"
            )
        if _monotonic() >= deadline:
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
