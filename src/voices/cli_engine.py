"""``voices engine install`` and ``voices model fetch``: the speech engine's environment and the pinned checkpoints.

On a DGX Spark ``engine install`` builds the worker's locked CPython 3.14.9 environment at the one path the service
uses, offline, from a folder of wheels; doctor reports it against its lock. On a Mac it refuses: the Mac's engine is
MLX inside this Voices install. ``model fetch`` says, for this home's pinned checkpoints, whether each snapshot is whole
in the hub folder this home reads, and changes nothing; with ``--download`` it fetches there what each one lacks, at
exactly its pinned commit, keeping every file already there. Neither runs as a client of the Spark's service.
``docs/spark-engine.md`` owns both.
"""

from pathlib import Path
from typing import Annotated

import typer

from voices.adapter.model_snapshot import download_snapshot
from voices.catalog import catalogue
from voices.checkpoints import (
    Checkpoint,
    checkpoints_document,
    complete_snapshots,
    downloads_disabled,
    find_checkpoints,
    home_hub,
)
from voices.cli_json import context_from_typer, emit_json, run_cli_action
from voices.cli_support import console, err_console
from voices.domain.errors import InvalidInputError, WrongHomeError
from voices.home import current_home
from voices.spark.engine_env import ENGINE_ID, PYTHON_VERSION
from voices.spark.engine_install import install, run_installer
from voices.spark.lane_setup import ROLE_WORDS
from voices.spark.places import SparkPlaces

_run = run_installer  # The installer's process runner and the checkpoint download, which tests replace.
_download = download_snapshot

engine_app = typer.Typer(help="Install the DGX Spark's speech engine environment, offline, from a folder of wheels.")
model_app = typer.Typer(help="Show, and fetch, this home's pinned model checkpoints.")


@engine_app.command("install")
def engine_install(
    ctx: typer.Context,
    wheelhouse: Annotated[
        Path, typer.Option("--wheelhouse", help="Folder holding a wheel for every package of the engine's lock.")
    ],
    python: Annotated[Path, typer.Option("--python", help=f"CPython {PYTHON_VERSION} to build the engine on.")],
) -> None:
    """Build the speech engine environment the DGX Spark's service runs its worker on: offline, only from the
    wheelhouse, every wheel checked against the lock's SHA-256. Repeating it changes nothing once installed."""
    context = context_from_typer(ctx)

    def run() -> None:
        if current_home() != "spark":
            raise WrongHomeError(
                "`voices engine install` builds a DGX Spark's speech engine. On this Mac the engine is MLX inside "
                "this Voices install; `voices doctor` shows it."
            )
        say = _quiet if context.json_output else _progress
        done = install(SparkPlaces.default().engine, wheelhouse.absolute(), python.absolute(), run=_run, say=say)
        engine = done.report
        if context.json_output:
            emit_json({"outcome": done.outcome, "replaced_unfinished": done.replaced_unfinished,
                       "engine": engine.document()})  # fmt: skip
            return
        if done.outcome == "already_installed":
            _say(f"The speech engine {ENGINE_ID} is already installed at {engine.path} as its lock names; nothing "
                 "changed.")  # fmt: skip
            return
        _say(f"Installed the speech engine {ENGINE_ID} at {engine.path}: CPython {PYTHON_VERSION} and the "
             f"{len(engine.packages or ())} packages of its lock.")  # fmt: skip

    run_cli_action(context, run)


@model_app.command("fetch")
def model_fetch(
    ctx: typer.Context,
    download: Annotated[
        bool,
        typer.Option("--download", help="Fetch what the checkpoints lack, at exactly their pinned commits; online."),
    ] = False,
) -> None:
    """Say whether each pinned checkpoint is whole in the hub folder this home reads; with --download, fetch what
    each lacks. Nothing changes without it."""
    context = context_from_typer(ctx)

    def run() -> None:
        home = current_home()
        pins, hub = catalogue(home), home_hub(home)
        if download and downloads_disabled():
            raise InvalidInputError(
                "HF_HUB_OFFLINE is set for this command, which keeps the Hugging Face client off the network, so "
                "nothing can be fetched. Run it again without HF_HUB_OFFLINE."
            )
        if download:
            say = _quiet if context.json_output else _fetching
            found, fetched = complete_snapshots(pins, hub, _download, create_hub=home == "mac", say=say)
        else:
            found, fetched = find_checkpoints(pins, hub), ()
        missing = [checkpoint.role for checkpoint in found if not checkpoint.present]
        if context.json_output:
            emit_json({"home": home, "download": download, **checkpoints_document(hub, found),
                       "fetched": list(fetched), "missing": missing})  # fmt: skip
            return
        for checkpoint in found:
            state = "fetched now" if checkpoint.role in fetched else checkpoint.short()
            _say(f"{ROLE_WORDS[checkpoint.role]}: {checkpoint.model_id} at {checkpoint.revision}, {state}.")
        if not missing:
            _say(f"Every pinned checkpoint is whole in {hub}.")
        else:
            _say(f"{len(missing)} of {len(found)} pinned checkpoints are not whole in {hub}: `voices model fetch "
                 "--download` fetches what they lack.")  # fmt: skip

    run_cli_action(context, run)


def _say(line: str) -> None:
    console.print(line, markup=False, highlight=False, soft_wrap=True)


def _quiet(_said: object) -> None:
    """JSON mode keeps stderr for problems only."""


def _progress(line: str) -> None:
    err_console.print(line, markup=False, highlight=False, soft_wrap=True)


def _fetching(checkpoint: Checkpoint) -> None:
    _progress(
        f"Fetching {checkpoint.model_id} at {checkpoint.revision} into {checkpoint.snapshot.parent.parent.parent}."
    )
