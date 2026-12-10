"""Reference voice creation workflows for design generation and prompt batches."""

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from voices.domain.contracts import (
    DesignPromptInput,
    DesignVoiceSource,
    VoiceDraft,
    VoiceRecord,
    require_non_empty_text,
    require_supported_language,
    require_voice_id,
)
from voices.domain.engine_contracts import Engine
from voices.domain.errors import InvalidInputError, VoicesError
from voices.store import publication
from voices.store.library_store import encode_wav, finalize_voice_record, require_voice_save
from voices.util.slug import display_name_from_voice_id
from voices.util.timestamps import utc_now


@dataclass(frozen=True, slots=True)
class PreparedDesignedVoice:
    """Generated design audio plus metadata awaiting the final persistence gate."""

    voice_draft: VoiceDraft
    audio_data: np.ndarray
    sample_rate: int


def prepare_designed_voice(
    *,
    voice_id: str,
    name: str | None,
    instruct: str,
    text: str,
    language: str,
    library: Path,
    overwrite: bool,
    engine: Engine,
) -> PreparedDesignedVoice:
    """Generate one VoiceDesign reference without writing it to the durable library."""
    voice_id = require_voice_id(voice_id)
    language = require_supported_language(language)
    instruct = require_non_empty_text("voice design prompt", instruct)
    text = require_non_empty_text("reference text", text)
    require_voice_save(library, voice_id, overwrite=overwrite)
    model_id, revision = engine.model("design")
    source = DesignVoiceSource(
        kind="design",
        model_id=model_id,
        instruct=instruct,
    )
    voice_draft = VoiceDraft(
        id=voice_id,
        name=name or display_name_from_voice_id(voice_id),
        created_at=utc_now(),
        language=language,
        base_model_id=engine.model("base")[0],
        reference_text=text,
        source=source,
    )
    generated = engine.design(text=voice_draft.reference_text, instruct=source.instruct, language=language)
    voice_draft.source = source.model_copy(update={"model_revision": revision, "runtime": generated.runtime})
    return PreparedDesignedVoice(
        voice_draft=voice_draft, audio_data=generated.samples, sample_rate=generated.sample_rate
    )


def save_prepared_designed_voice(
    *,
    library: Path,
    prepared: PreparedDesignedVoice,
    overwrite: bool,
) -> VoiceRecord:
    """Persist a prepared design voice after the caller's final cancellation gate."""
    reference_wav = encode_wav(prepared.audio_data, prepared.sample_rate)
    return publication.publish_voice(
        library,
        finalize_voice_record(prepared.voice_draft, reference_wav),
        reference_wav,
        overwrite=overwrite,
        publication_id=publication.new_publication_id(),
    )


def create_designed_voice(
    *,
    voice_id: str,
    name: str | None,
    instruct: str,
    text: str,
    language: str,
    library: Path,
    overwrite: bool,
    engine: Engine,
) -> VoiceRecord:
    """Create and persist one VoiceDesign-generated reference voice."""
    prepared = prepare_designed_voice(
        voice_id=voice_id,
        name=name,
        instruct=instruct,
        text=text,
        language=language,
        library=library,
        overwrite=overwrite,
        engine=engine,
    )
    return save_prepared_designed_voice(library=library, prepared=prepared, overwrite=overwrite)


def create_voice_batch(
    *,
    prompts: list[DesignPromptInput],
    default_text: str | None,
    default_language: str,
    library: Path,
    overwrite: bool,
    engine: Engine,
) -> tuple[list[VoiceRecord], list[tuple[str, VoicesError]]]:
    """Create a batch of designed voices while continuing past recoverable failures, kept for the caller to word."""
    successes: list[VoiceRecord] = []
    failures: list[tuple[str, VoicesError]] = []
    for prompt in prompts:
        text = prompt.text or default_text
        if text is None:
            failures.append((prompt.id, InvalidInputError("No reference line provided.")))
            continue
        try:
            successes.append(
                create_designed_voice(
                    voice_id=prompt.id,
                    name=prompt.name or None,
                    instruct=prompt.instruct,
                    text=text,
                    language=prompt.language or default_language,
                    library=library,
                    overwrite=overwrite,
                    engine=engine,
                )
            )
        except VoicesError as exc:
            failures.append((prompt.id, exc))
    return successes, failures
