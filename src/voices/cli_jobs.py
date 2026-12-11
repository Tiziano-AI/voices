"""``voices jobs show|wait|cancel``: one job of the Voices service running on a DGX Spark, or of a Mac's Studio.

The job is the listener's, made by a command or in the Studio: these commands read it, wait for it to end, or ask
it to stop, and start nothing. ``wait`` exits 0 once the job has ended, however it ended, which its document says;
Ctrl-C stops waiting and leaves the job running. ``docs/spark-cli.md`` owns this contract.
"""

from typing import Annotated

import typer
from rich.table import Table

from voices.cli_json import CliContext, context_from_typer, emit_json, model_object, run_cli_action
from voices.cli_spark import on_spark, progress
from voices.cli_support import console
from voices.domain.errors import CommandInterruptedError, InvalidInputError
from voices.edge.job_views import JobView
from voices.spark.client import ServiceClient
from voices.spark.follow import Follower, cancelled_words, progress_line

jobs_app = typer.Typer(help="Show, wait for or cancel one job of the running Voices service or Studio.")

JobIdArgument = Annotated[str, typer.Argument(help="The job's id, as its command or the Studio shows it.")]
PortOption = Annotated[
    int | None,
    typer.Option(
        "--port",
        min=1,
        max=65535,
        help="Port of a Mac Studio's 127.0.0.1 listener, as `voices ui --port` gave it; leave it out on a DGX Spark.",
    ),
]


@jobs_app.command("show")
def show_job(ctx: typer.Context, job_id: JobIdArgument, port: PortOption = None) -> None:
    """Show how one job stands: waiting and why, running, or how it ended."""
    context = context_from_typer(ctx)
    run_cli_action(context, lambda: _shown(context, _follower(context, port).view(_checked(job_id))))


@jobs_app.command("wait")
def wait_job(ctx: typer.Context, job_id: JobIdArgument, port: PortOption = None) -> None:
    """Wait until one job ends, saying why it waits; Ctrl-C stops waiting and leaves the job running."""
    context = context_from_typer(ctx)

    def run() -> None:
        jobs = _follower(context, port)
        try:
            view = jobs.follow(jobs.view(_checked(job_id)))
        except KeyboardInterrupt:
            raise CommandInterruptedError(
                f"Stopped waiting; job {job_id} goes on. `voices jobs cancel {job_id}` cancels it."
            ) from None
        _shown(context, view)

    run_cli_action(context, run)


@jobs_app.command("cancel")
def cancel_job(ctx: typer.Context, job_id: JobIdArgument, port: PortOption = None) -> None:
    """Cancel one job: a waiting job ends at once, a running one once its current step stops."""
    context = context_from_typer(ctx)

    def run() -> None:
        view = _follower(context, port).cancel(_checked(job_id))
        if context.json_output:
            emit_json(model_object(view))
        elif view.state == "cancelled":
            console.print(cancelled_words(view))
        elif view.state in ("done", "failed"):
            console.print(f"Job {view.id} had already ended ({view.state}); there was nothing to cancel.")
        else:
            held = (
                " The service cannot save the cancel yet and records it once it can save its work again; if it "
                "restarts before then, it forgets the cancel and the job may run again, so cancel it again then."
                if view.cancel_held
                else ""
            )
            console.print(f"Asked job {view.id} to stop; it ends once its current step stops.{held}")

    run_cli_action(context, run)


def _follower(context: CliContext, port: int | None) -> Follower:
    """The running listener of this home (on 8765 unless ``port``), refusing one of another version."""
    client = ServiceClient(port, home="spark" if on_spark() else "mac")
    client.connect()
    return Follower(client, None if context.json_output else progress)


def _checked(job_id: str) -> str:
    """A job id is 32 lowercase hexadecimal characters; anything else is no job (and no path to send)."""
    if len(job_id) != 32 or any(character not in "0123456789abcdef" for character in job_id):
        raise InvalidInputError(f"'{job_id}' is not a job id: a job id is 32 characters, 0-9 and a-f.")
    return job_id


def _shown(context: CliContext, view: JobView) -> None:
    if context.json_output:
        emit_json(model_object(view))
        return
    table = Table(title=f"Job {view.id}", show_header=False, box=None, pad_edge=False)
    table.add_column("Key", style="bold")
    table.add_column("Value", overflow="fold")
    table.add_row("kind", view.kind)
    asked = " (cancel asked)" if view.cancel_requested and view.state != "cancelled" else ""
    table.add_row("state", f"{view.state}{asked}")
    table.add_row("now", progress_line(view) or f"Ended {view.since:%Y-%m-%d %H:%M:%S %Z}.")
    for stage in view.stages:
        made = stage.voice_id or (stage.artifact.record.output_audio if stage.artifact is not None else "")
        why = f": {stage.error.message}" if stage.error is not None else (f": {made}" if made else "")
        table.add_row(f"step {stage.index + 1}", f"{stage.state}{why}")
    console.print(table)
