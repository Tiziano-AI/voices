"""Root CLI commands for diagnostics, language discovery, and studio launch."""

import os
import shutil
from pathlib import Path
from typing import Annotated

import typer
from huggingface_hub.constants import HF_HUB_CACHE
from rich.table import Table

from voices.catalog import MAC
from voices.cli_json import collection_payload, context_from_typer, emit_json, run_cli_action
from voices.cli_support import LibraryOption, console
from voices.config import DEFAULT_OUTPUT_DIR, get_library_path
from voices.domain.contracts import SUPPORTED_LANGUAGE_LABELS
from voices.domain.errors import InvalidInputError, WrongHomeError
from voices.edge.app import LaunchOptions, launch_edge_server, studio_url
from voices.edge.local_admission import parse_public_origin
from voices.home import current_home
from voices.runtime_identity import get_runtime_identity
from voices.spark.doctor import spark_rows, spark_sections
from voices.spark.places import SparkPlaces, check
from voices.spark.service_status import read_status
from voices.spark.systemctl import UserUnit
from voices.store.library_store import list_voice_records
from voices.studio_bundle import studio_bundle_path


def register_diagnostic_commands(root: typer.Typer) -> None:
    """Register root commands that inspect readiness, languages, and the bundled studio."""

    @root.command("ui")
    def ui(
        ctx: typer.Context,
        port: Annotated[
            int, typer.Option("--port", min=1, max=65535, help="Port of the studio's 127.0.0.1 listener.")
        ] = 8765,
        no_open: Annotated[bool, typer.Option("--no-open", help="Do not open the browser automatically.")] = False,
        public_origin: Annotated[
            str | None,
            typer.Option(
                "--public-origin",
                help="Exact https:// origin of a public hostname whose proxy forwards to this listener.",
            ),
        ] = None,
        library: LibraryOption = None,
    ) -> None:
        """Launch the bundled browser studio on 127.0.0.1."""
        context = context_from_typer(ctx)

        def run() -> None:
            if current_home() == "spark":
                raise WrongHomeError(
                    "On a DGX Spark the Voices service serves the Studio: `voices service start` starts it."
                )
            if context.json_output:
                raise InvalidInputError("JSON mode does not launch the browser studio.")
            lib = get_library_path(library)
            origin = None if public_origin is None else parse_public_origin(public_origin)
            engine = context.engine()
            console.print(f"[cyan]Studio:[/] {studio_url(port)}")
            if origin is not None:
                console.print(f"[cyan]Public origin:[/] {origin.origin}")
            launch_edge_server(
                library=lib,
                out_dir=DEFAULT_OUTPUT_DIR,
                launch=LaunchOptions(port=port, open_browser=not no_open, public_origin=origin),
                engine=engine,
                compute=context.compute,
            )

        run_cli_action(context, run)

    @root.command()
    def doctor(ctx: typer.Context, library: LibraryOption = None) -> None:
        """Inspect local product readiness without loading models."""
        context = context_from_typer(ctx)

        def run() -> None:
            if current_home() == "spark":
                _spark_doctor(library, json_output=context.json_output)
                return
            if context.json_output:
                payload = _doctor_payload(library)
                payload["compute"] = context.compute.describe()
                emit_json(payload)
                return

            lib = get_library_path(library)
            records = list_voice_records(lib)
            ffmpeg_path = shutil.which("ffmpeg")
            table = Table(title="Voices Doctor", show_header=False)
            table.add_column("Check", style="bold", no_wrap=True)
            table.add_column("Value", overflow="fold")
            table.add_row("library", _readiness_value(lib))
            table.add_row("voices", str(len(records)))
            table.add_row("outputs", _readiness_value(DEFAULT_OUTPUT_DIR))
            web_dist = studio_bundle_path()
            table.add_row("studio bundle", _readiness_value(web_dist, required_file=web_dist / "index.html"))
            ffmpeg_value = ffmpeg_path if ffmpeg_path is not None else "missing; clone and record need ffmpeg"
            table.add_row("ffmpeg", str(ffmpeg_value))
            runtime = get_runtime_identity()
            table.add_row("python", f"{runtime.python} ({runtime.executable})")
            table.add_row("source", runtime.source_sha256)
            table.add_row(
                "compute",
                context.compute.backend + (f" ({context.compute.ssh_host})" if context.compute.ssh_host else ""),
            )
            table.add_row("model cache", str(Path(HF_HUB_CACHE).expanduser().resolve()))
            console.print(table)

        run_cli_action(context, run)

    @root.command()
    def languages(ctx: typer.Context) -> None:
        """List supported language labels."""
        context = context_from_typer(ctx)

        def run() -> None:
            items: list[dict[str, object]] = [{"language": language} for language in SUPPORTED_LANGUAGE_LABELS]
            if context.json_output:
                emit_json(collection_payload(items, None))
                return
            table = Table(title="Languages")
            table.add_column("language")
            for language in SUPPORTED_LANGUAGE_LABELS:
                table.add_row(language)
            console.print(table)

        run_cli_action(context, run)


def _spark_doctor(library: Path | None, *, json_output: bool) -> None:
    """Report this DGX Spark's readiness for its service, and how the service stands, without asking the GPU host."""
    places = SparkPlaces.default()
    readiness, status = check(places), read_status(places, UserUnit())
    lib = get_library_path(library)
    if json_output:
        emit_json({"home": "spark", **_common_payload(library), **spark_sections(readiness, status)})
        return
    runtime = get_runtime_identity()
    table = Table(title="Voices Doctor", show_header=False)
    table.add_column("Check", style="bold", no_wrap=True)
    table.add_column("Value", overflow="fold")
    table.add_row("home", "DGX Spark")
    table.add_row("library", _readiness_value(lib))
    table.add_row("voices", str(len(list_voice_records(lib))))
    table.add_row("python", f"{runtime.python} ({runtime.executable})")
    table.add_row("source", runtime.source_sha256)
    for check_name, value in spark_rows(readiness, status):
        table.add_row(check_name, value)
    console.print(table)


def _readiness_value(path: Path, required_file: Path | None = None) -> str:
    """Render one path with a simple existence state."""
    resolved = path.expanduser().resolve(strict=False)
    if required_file is None:
        ready = resolved.exists()
    else:
        ready = required_file.expanduser().resolve(strict=False).is_file()
    state = "ready" if ready else "missing"
    return f"{resolved} ({state})"


def _library_source(cli_override: Path | None) -> dict[str, object]:
    """Return the active library source and documented precedence."""
    env_value = os.environ.get("VOICES_LIBRARY")
    if cli_override is not None:
        source = "cli"
        detail = "--library"
    elif env_value:
        source = "env"
        detail = "VOICES_LIBRARY"
    else:
        source = "default"
        detail = "~/.voices"
    return {
        "source": source,
        "detail": detail,
        "precedence": ["--library", "VOICES_LIBRARY", "~/.voices"],
    }


def _common_payload(library: Path | None) -> dict[str, object]:
    """What doctor reports alike on both homes: the library and this process's runtime."""
    lib = get_library_path(library)
    return {
        "auth_required": False,
        "library": {
            **_library_source(library),
            "path": str(lib),
            "exists": lib.exists(),
            "voice_count": len(list_voice_records(lib)),
        },
        "runtime": get_runtime_identity().model_dump(mode="json"),
    }


def _doctor_payload(library: Path | None) -> dict[str, object]:
    """Build the Mac's readiness payload without loading MLX models."""
    output_root = DEFAULT_OUTPUT_DIR.expanduser().resolve(strict=False)
    web_dist = studio_bundle_path()
    web_index = web_dist / "index.html"
    ffmpeg_path = shutil.which("ffmpeg")
    pins = MAC.pins
    return {
        "home": "mac",
        **_common_payload(library),
        "outputs": {
            "path": str(output_root),
            "exists": output_root.exists(),
        },
        "studio_bundle": {
            "path": str(web_dist),
            "index_html": str(web_index),
            "ready": web_index.is_file(),
        },
        "ffmpeg": {
            "ready": ffmpeg_path is not None,
            "path": ffmpeg_path,
        },
        "model_cache": str(Path(HF_HUB_CACHE).expanduser().resolve()),
        "models": {
            "base": pins["base"].model_id,
            "voice_design": pins["design"].model_id,
            "stt": pins["asr"].model_id,
            "aligner": pins["align"].model_id,
        },
        "model_revisions": {
            "base": pins["base"].revision,
            "voice_design": pins["design"].revision,
            "stt": pins["asr"].revision,
            "aligner": pins["align"].revision,
        },
    }
