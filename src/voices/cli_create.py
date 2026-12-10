"""Design creation commands for the voices CLI."""

import functools
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table
from rich.text import Text

from voices.cli_json import collection_payload, context_from_typer, emit_json, model_object, run_cli_action
from voices.cli_spark import on_spark, spark_service
from voices.cli_support import (
    LibraryOption,
    cli_error_message,
    console,
    default_display_name,
    err_console,
    resolve_optional_name,
)
from voices.config import DEFAULT_LANGUAGE, get_library_path
from voices.domain.contracts import (
    DesignPromptInput,
    VoiceRecord,
    VoiceSaveOutcome,
    require_non_empty_text,
    require_supported_language,
    require_voice_id,
)
from voices.domain.errors import InvalidInputError, VoicesError
from voices.jobs.stages import DesignRow
from voices.spark.remote import Remote
from voices.store.library_store import voice_save_outcome
from voices.util.prompt_loader import load_prompts
from voices.workflow.design_voice import create_designed_voice, create_voice_batch

create_app = typer.Typer()

MISSING_REFERENCE_LINE = 'missing: give this row a "text" or pass --text'
SAVE_NOTES: dict[VoiceSaveOutcome, Text] = {
    "create": Text(),
    "replace": Text("replaces the saved voice with this id", style="yellow"),
    "refuse": Text("already exists: pass --overwrite to replace it, or use another id", style="red"),
}


@dataclass(frozen=True, slots=True)
class _PlannedVoice:
    """One voice a dry run would create, with the line its reference recording will speak."""

    id: str
    name: str
    language: str
    description: str
    reference_line: str | None
    save: VoiceSaveOutcome


def _dry_run_table(title: str, voices: list[_PlannedVoice]) -> Table:
    """Show each planned voice's description beside its reference line, wrapped rather than cut."""
    table = Table(title=title, show_lines=True)
    table.add_column("Voice", overflow="fold")
    table.add_column("Description", max_width=50, overflow="fold")
    table.add_column("Reference line", max_width=50, overflow="fold")
    for voice in voices:
        lines = [Text(voice.id, style="bold"), Text(voice.name), Text(voice.language, style="dim")]
        identity = Text("\n").join([*lines, SAVE_NOTES[voice.save]] if voice.save != "create" else lines)
        if voice.reference_line is None:
            reference_line = Text(MISSING_REFERENCE_LINE, style="red")
        else:
            reference_line = Text(voice.reference_line)
        table.add_row(identity, Text(voice.description), reference_line)
    return table


@create_app.command()
def design(
    ctx: typer.Context,
    id: Annotated[str, typer.Option("--id", help="Voice identifier.")],
    instruct: Annotated[str, typer.Option("--instruct", help="Voice design description, written in English.")],
    text: Annotated[str, typer.Option("--text", help="Reference line: a typical line, saved with the voice.")],
    name: Annotated[str | None, typer.Option("--name", help="Display name.")] = None,
    language: Annotated[
        str,
        typer.Option("--language", help="Language for VoiceDesign generation."),
    ] = DEFAULT_LANGUAGE,
    library: LibraryOption = None,
    overwrite: Annotated[bool, typer.Option("--overwrite", help="Overwrite existing voice.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Validate and preview without generating.")] = False,
) -> None:
    """Create a single voice from a design description."""
    context = context_from_typer(ctx)

    def run() -> None:
        service = spark_service(context, library=library) if on_spark() else None
        lib = get_library_path(library) if service is None else service.library
        saved = voice_save_outcome if service is None else _service_outcome(service)
        resolved_id = require_voice_id(id)
        resolved_language = require_supported_language(language)
        resolved_name = resolve_optional_name(name)
        resolved_instruct = require_non_empty_text("voice design prompt", instruct)
        resolved_text = require_non_empty_text("reference line", text)
        if dry_run:
            planned = _PlannedVoice(
                id=resolved_id,
                name=resolved_name or default_display_name(resolved_id),
                language=resolved_language,
                description=resolved_instruct,
                reference_line=resolved_text,
                save=saved(lib, resolved_id, overwrite=overwrite),
            )
            payload: dict[str, object] = {
                "voice": {
                    "id": planned.id,
                    "name": planned.name,
                    "language": planned.language,
                    "source_kind": "design",
                    "description": planned.description,
                    "reference_text": planned.reference_line,
                },
                "dry_run": True,
                "save": planned.save,
                "paths": {
                    "voice": str(lib / resolved_id),
                    "reference_audio": str(lib / resolved_id / "reference.wav"),
                    "metadata": str(lib / resolved_id / "voice.json"),
                },
            }
            if context.json_output:
                emit_json(payload)
                return
            console.print(_dry_run_table("Dry Run — nothing generated or saved", [planned]))
            return
        if service is not None:
            row = DesignRow(
                voice_id=resolved_id,
                name=resolved_name,
                instruct=resolved_instruct,
                text=resolved_text,
                language=resolved_language,
            )
            designed = service.design([row], overwrite=overwrite)[0]
            if isinstance(designed, VoicesError):
                raise designed
            record = designed
        else:
            record = create_designed_voice(
                voice_id=resolved_id,
                name=resolved_name,
                instruct=resolved_instruct,
                text=resolved_text,
                language=resolved_language,
                library=lib,
                overwrite=overwrite,
                engine=context.engine(),
                compute=context.compute,
            )
        if context.json_output:
            emit_json(
                {
                    "voice": model_object(record),
                    "paths": {
                        "voice": str(lib / record.id),
                        "reference_audio": str(lib / record.id / "reference.wav"),
                        "metadata": str(lib / record.id / "voice.json"),
                    },
                }
            )
            return
        console.print(f"[green]Created voice:[/] {record.id} → {lib / record.id}")

    run_cli_action(context, run)


@create_app.command("design-batch")
def design_batch(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="JSONL or TXT prompt file.")],
    text: Annotated[str | None, typer.Option("--text", help="Reference line for rows without their own text.")] = None,
    language: Annotated[
        str,
        typer.Option("--language", help="Language for VoiceDesign generation."),
    ] = DEFAULT_LANGUAGE,
    library: LibraryOption = None,
    overwrite: Annotated[bool, typer.Option("--overwrite", help="Overwrite existing voices.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview without generating.")] = False,
) -> None:
    """Generate multiple voices from a prompt file."""
    context = context_from_typer(ctx)

    def run() -> None:
        service = spark_service(context, library=library) if on_spark() else None
        lib = get_library_path(library) if service is None else service.library
        saved = voice_save_outcome if service is None else _service_outcome(service)
        resolved_language = require_supported_language(language)
        # One checked shared line, as the Studio form checks it, for loading, the dry run and the real run.
        shared_text = None if text is None else require_non_empty_text("--text", text)
        prompts = load_prompts(file, default_text=shared_text, default_language=resolved_language)
        if dry_run:
            planned = [
                _PlannedVoice(
                    id=prompt.id,
                    name=prompt.name or default_display_name(prompt.id),
                    language=prompt.language or resolved_language,
                    description=prompt.instruct,
                    reference_line=prompt.text or shared_text,
                    save=saved(lib, prompt.id, overwrite=overwrite),
                )
                for prompt in prompts
            ]
            if context.json_output:
                items: list[dict[str, object]] = [
                    {
                        "id": voice.id,
                        "name": voice.name,
                        "language": voice.language,
                        "instruct": voice.description,
                        "text": voice.reference_line,
                        "save": voice.save,
                    }
                    for voice in planned
                ]
                emit_json(collection_payload(items, len(items)))
                return
            console.print(_dry_run_table("Dry Run — nothing generated or saved", planned))
            return
        if service is not None:
            successes, failures = _service_batch(service, prompts, shared_text, resolved_language, overwrite)
        else:
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                console=err_console if context.json_output else console,
            ) as progress:
                progress.add_task("Generating voices…", total=len(prompts))
                successes, failures = create_voice_batch(
                    prompts=prompts,
                    default_text=shared_text,
                    default_language=resolved_language,
                    library=lib,
                    overwrite=overwrite,
                    engine=context.engine(),
                    compute=context.compute,
                )
        if context.json_output:
            success_items: list[dict[str, object]] = [
                {
                    "status": "ok",
                    "voice": model_object(record),
                    "paths": {
                        "voice": str(lib / record.id),
                        "reference_audio": str(lib / record.id / "reference.wav"),
                        "metadata": str(lib / record.id / "voice.json"),
                    },
                }
                for record in successes
            ]
            failure_items: list[dict[str, object]] = [
                {
                    "status": "error",
                    "id": voice_id,
                    "message": cli_error_message(error),
                }
                for voice_id, error in failures
            ]
            emit_json(collection_payload([*success_items, *failure_items], len(prompts)))
            if failures:
                raise SystemExit(4)
            return
        table = Table(title="Batch Results")
        table.add_column("ID")
        table.add_column("Name")
        table.add_column("Status")
        for record in successes:
            table.add_row(record.id, record.name, "[green]OK[/]")
        for voice_id, error in failures:
            table.add_row(voice_id, "", f"[red]{cli_error_message(error)}[/]")
        console.print(table)
        if failures:
            raise SystemExit(4)

    run_cli_action(context, run)


def _service_outcome(service: Remote) -> Callable[..., VoiceSaveOutcome]:
    """A dry run's save outcome as :func:`voice_save_outcome` decides it, from the voices the DGX Spark's service
    lists, asked once."""
    saved = functools.cache(lambda: frozenset(voice.id for voice in service.voices()))

    def outcome(_library: Path, voice_id: str, *, overwrite: bool) -> VoiceSaveOutcome:
        if voice_id not in saved():
            return "create"
        return "replace" if overwrite else "refuse"

    return outcome


def _service_batch(
    service: Remote, prompts: list[DesignPromptInput], shared_text: str | None, language: str, overwrite: bool
) -> tuple[list[VoiceRecord], list[tuple[str, VoicesError]]]:
    """Design a prompt file's voices in the DGX Spark's service, as one job: what the Mac's batch returns."""
    rows = [
        DesignRow(
            voice_id=prompt.id,
            name=prompt.name or None,
            instruct=prompt.instruct,
            text=prompt.text or shared_text,
            language=prompt.language or language,
        )
        for prompt in prompts
    ]
    sent = [row for row in rows if row.text is not None]
    designed = iter(service.design(sent, overwrite=overwrite) if sent else [])
    successes: list[VoiceRecord] = []
    failures: list[tuple[str, VoicesError]] = []
    for row in rows:
        outcome = next(designed) if row.text is not None else InvalidInputError("No reference line provided.")
        if isinstance(outcome, VoicesError):
            failures.append((row.voice_id or "", outcome))
        else:
            successes.append(outcome)
    return successes, failures
