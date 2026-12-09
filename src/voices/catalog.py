"""Each home's pinned model checkpoints: the machine picks the catalogue, never a flag or setting."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from voices.domain.engine_contracts import ModelPin, Role
from voices.domain.errors import InvalidInputError
from voices.domain.revisions import require_model_revision
from voices.home import Home


@dataclass(frozen=True, slots=True)
class Catalogue:
    """One home's checkpoint per role at a full commit, and whether a caller may select another commit of it."""

    pins: Mapping[Role, ModelPin]
    other_revisions: bool

    def model(self, role: Role, revision: str | None = None) -> ModelPin:
        """Return the role's checkpoint at its pin, or at a caller's full commit where this home allows one."""
        pinned = self.pins[role]
        if revision is None:
            return pinned
        selected = require_model_revision(revision)
        if selected != pinned.revision and not self.other_revisions:
            raise InvalidInputError(f"This home has only its pinned {role} checkpoint, revision {pinned.revision}.")
        return ModelPin(pinned.model_id, selected)


# MLX conversions, resolved through the shared Hugging Face cache; render, transcribe and align may name another
# commit, which is then fetched into that cache on first use.
MAC = Catalogue(
    pins=MappingProxyType(
        {
            "design": ModelPin(
                "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-bf16", "7d3824abff87e49756bb0f83fb5411de75d160c4"
            ),
            "base": ModelPin("mlx-community/Qwen3-TTS-12Hz-1.7B-Base-bf16", "a6eb4f68e4b056f1215157bb696209bc82a6db48"),
            "asr": ModelPin("mlx-community/Qwen3-ASR-1.7B-bf16", "e1f6c266914abc5a46e8756e02580f834a6cf8a7"),
            "align": ModelPin(
                "mlx-community/Qwen3-ForcedAligner-0.6B-bf16", "53c8c0e46733eec430e4b53dd6471d0e5dee45f8"
            ),
        }
    ),
    other_revisions=True,
)

# The upstream checkpoints the DGX Spark home serves; it has no other commit of them.
SPARK = Catalogue(
    pins=MappingProxyType(
        {
            "design": ModelPin("Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", "5ecdb67327fd37bb2e042aab12ff7391903235d3"),
            "base": ModelPin("Qwen/Qwen3-TTS-12Hz-1.7B-Base", "fd4b254389122332181a7c3db7f27e918eec64e3"),
            "asr": ModelPin("Qwen/Qwen3-ASR-1.7B-hf", "bcd2b5b7f32b480ab5790554cfa8347f246a14f3"),
            "align": ModelPin("Qwen/Qwen3-ForcedAligner-0.6B-hf", "c07281df297b9905d24a508279258cccf987a064"),
        }
    ),
    other_revisions=False,
)

_CATALOGUES: Mapping[Home, Catalogue] = MappingProxyType({"mac": MAC, "spark": SPARK})


def catalogue(home: Home) -> Catalogue:
    """Return one home's catalogue."""
    return _CATALOGUES[home]
