"""How a library, outputs or engine command runs on a DGX Spark: as a client of the Voices service there.

Each such command branches on :func:`on_spark` and, there, reaches the service through :func:`spark_service`; it
then renders what the service returned exactly as the Mac renders what it computed. Commands that need speakers or
a microphone refuse before asking anything (``device_unavailable``). ``docs/spark-cli.md`` owns this contract.
"""

from pathlib import Path
from typing import Final, Never

import typer

from voices.cli_json import CliContext
from voices.cli_support import err_console
from voices.domain.errors import DeviceUnavailableError, InvalidInputError, UnsupportedHomeError
from voices.home import current_home
from voices.spark.remote import Remote, connect

NO_SPEAKERS: Final = "This DGX Spark has no speakers for Voices to play through."
NO_MICROPHONE: Final = "This DGX Spark has no microphone for Voices to record from."
RECORD_ELSEWHERE: Final = (
    "Record in the Studio in your browser, or record on another machine and review the file here with "
    "`voices clone review --audio <file> --review-out <review.json>`."
)
SAY_INSTEAD: Final = f'{NO_SPEAKERS} Save the line with `voices render <voice> "<text>"`, or listen in the Studio.'
PLAY_INSTEAD: Final = f"{NO_SPEAKERS} Leave out --play: the WAV is saved, and the Studio in your browser plays it."
RECORD_INSTEAD: Final = f"{NO_MICROPHONE} {RECORD_ELSEWHERE}"
PLAN_INSTEAD: Final = f"`voices record plan` plans a recording from this machine's microphone. {RECORD_INSTEAD}"


def on_spark() -> bool:
    """Whether this command runs on a DGX Spark, where the service owns the library, the outputs and the GPU."""
    try:
        return current_home() == "spark"
    except UnsupportedHomeError:
        return False


def no_device(words: str) -> Never:
    """Refuse a command that needs speakers or a microphone this home does not have."""
    raise DeviceUnavailableError(words)


def spark_service(
    context: CliContext, *, library: Path | None = None, uses_library: bool = True, out_dir: Path | None = None
) -> Remote:
    """Reach this DGX Spark's service for one command: ``uses_library`` when it reads or changes voices, and
    ``out_dir`` only when the person gave ``--out-dir``."""
    if context.compute.backend == "dgx":
        raise InvalidInputError(
            "--compute dgx reaches a DGX from a Mac. On this DGX Spark every command already runs on its GPU "
            "through the Voices service: leave it out."
        )
    say = None if context.json_output else progress
    return connect(say=say, library=library, uses_library=uses_library, out_dir=out_dir)


def given[T](ctx: typer.Context, name: str, value: T) -> T | None:
    """The option's value when the person gave it, None when it is the default."""
    source = ctx.get_parameter_source(name)
    return None if source is None or source.name == "DEFAULT" else value


def progress(line: str) -> None:
    """Tell a person, on stderr, one line of why the command waits."""
    err_console.print(line, markup=False, highlight=False)
