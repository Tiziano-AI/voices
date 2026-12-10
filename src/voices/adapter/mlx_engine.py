"""The Mac home's engine: MLX in this process, behind the same seam the DGX Spark's worker serves.

Each call names its checkpoint from the Mac catalogue, observes this installation's runtime identity before
generating, and hands the work to one MLX adapter. The adapters own `serialized_mlx_runtime()`: loading, every
generated chunk with its post-yield cleanup, and cache clearing all run under that one process-wide lock, so
this class adds no concurrency of its own and cannot be stopped mid-call.
"""

from importlib.util import find_spec

import numpy as np

from voices.adapter.mlx_align import align_audio
from voices.adapter.mlx_qwen import design_reference_audio, synthesize_reference_voice
from voices.adapter.mlx_stt import transcribe_audio
from voices.catalog import MAC, Catalogue
from voices.domain.alignment_contracts import OPTIONAL_ALIGNMENT_TOKENIZERS
from voices.domain.engine_contracts import EngineAlignment, EngineAudio, EngineTranscript, ModelPin, Role
from voices.domain.errors import MissingDependencyError
from voices.runtime_identity import get_runtime_identity


class MlxEngine:
    """Design, speak, recognize and align with the Mac's MLX checkpoints in this process."""

    def __init__(self, catalogue: Catalogue = MAC) -> None:
        """Serve one catalogue's checkpoints; the Mac's unless a caller names another."""
        self._catalogue = catalogue

    def model(self, role: Role, revision: str | None = None) -> ModelPin:
        """Return the catalogue's checkpoint for a role, at its pin or at a caller's full commit."""
        return self._catalogue.model(role, revision)

    def design(self, *, text: str, instruct: str, language: str) -> EngineAudio:
        """Generate a new reference voice with the pinned VoiceDesign checkpoint."""
        model = self.model("design")
        runtime = get_runtime_identity()
        samples, sample_rate = design_reference_audio(
            text=text, instruct=instruct, language=language, model_id=model.model_id, model_revision=model.revision
        )
        return EngineAudio(samples, sample_rate, runtime)

    def speak(
        self, *, text: str, language: str, reference_audio: bytes, reference_text: str, revision: str
    ) -> EngineAudio:
        """Speak in a reference voice with the Base checkpoint at one commit."""
        model = self.model("base", revision)
        runtime = get_runtime_identity()
        samples, sample_rate = synthesize_reference_voice(
            text=text,
            language=language,
            reference_audio=reference_audio,
            reference_text=reference_text,
            model_id=model.model_id,
            model_revision=model.revision,
        )
        return EngineAudio(samples, sample_rate, runtime)

    def recognize(self, *, audio16k: np.ndarray, language: str, revision: str) -> EngineTranscript:
        """Recognize speech from audio alone with the ASR checkpoint at one commit."""
        model = self.model("asr", revision)
        runtime = get_runtime_identity()
        draft = transcribe_audio(audio16k, language, model_id=model.model_id, model_revision=model.revision)
        return EngineTranscript(draft, runtime)

    def require_alignment(self, language: str) -> None:
        """Refuse a language whose optional word splitter is not installed here."""
        tokenizer = OPTIONAL_ALIGNMENT_TOKENIZERS.get(language)
        if tokenizer and find_spec(tokenizer) is None:
            raise MissingDependencyError(f"{language} forced alignment requires the optional '{tokenizer}' tokenizer.")

    def align(self, *, audio16k: np.ndarray, text: str, language: str, revision: str) -> EngineAlignment:
        """Estimate supplied-word times with the forced aligner at one commit, refusing before any model work."""
        self.require_alignment(language)
        model = self.model("align", revision)
        runtime = get_runtime_identity()
        words = align_audio(audio16k, text, language, model.revision, model_id=model.model_id)
        return EngineAlignment(tuple(words), runtime)
