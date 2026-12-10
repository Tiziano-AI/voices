"""Canonical CLI ingress for recognition from an existing WAV."""

from pathlib import Path
from typing import Annotated

import typer

from voices.cli_json import context_from_typer, emit_json, model_object, run_cli_action
from voices.cli_spark import on_spark, spark_service
from voices.cli_support import console
from voices.domain.contracts import require_supported_language
from voices.workflow.transcribe_speech import read_wav_source, resolve_audio_source, transcribe_speech


def register_transcription_commands(root: typer.Typer) -> None:
    @root.command()
    def transcribe(
        ctx: typer.Context,
        audio: Annotated[Path, typer.Option("--audio", help="Existing WAV file; never modified.")],
        language: Annotated[
            str, typer.Option("--language", help="Public Voices language label, for example English or Italian.")
        ],
        model_revision: Annotated[
            str, typer.Option("--model-revision", help="Required exact ASR model commit SHA (40 hex characters).")
        ],
    ) -> None:
        """Recognize words from a WAV; no capture, playback or voice/library writes.

        Runs local ASR and may download its pinned snapshot to the shared model cache.
        Global --json returns transcript, input audio hashes, model and runtime identity.
        No supplied transcript is accepted; recognition is not a quality verdict.
        """
        context = context_from_typer(ctx)

        def run() -> None:
            if on_spark():
                service = spark_service(context, uses_library=False)
                source, spoken = resolve_audio_source(audio), require_supported_language(language)
                sent = read_wav_source(source)
                result = service.transcribe(source, sent, language=spoken, model_revision=model_revision)
            else:
                result = transcribe_speech(
                    audio=audio,
                    language=language,
                    model_revision=model_revision,
                    engine=context.engine(),
                    compute=context.compute,
                )
            if context.json_output:
                emit_json(model_object(result))
                return
            console.print(result.transcript, markup=False, highlight=False)

        run_cli_action(context, run)
