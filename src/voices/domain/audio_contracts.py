"""Identity of source audio and the exact normalized waveform used by inference."""

import hashlib
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field


class AudioIdentity(BaseModel):
    """Original file identity and the exact normalized array given to the model."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    normalized_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    normalized_dtype: Literal["<f4"] = "<f4"
    channels: Literal[1] = 1
    sample_rate: Literal[16000] = 16000
    duration_seconds: float = Field(gt=0)
    waveform_basis: Literal["ffmpeg-normalized-mono-pcm16-to-float32"] = "ffmpeg-normalized-mono-pcm16-to-float32"


def normalized_audio_identity(path: str, sha256: str, normalized: np.ndarray, sample_rate: int) -> AudioIdentity:
    """Identify a source by its name and bytes' digest, and the exact little-endian float32 waveform a model gets."""
    return AudioIdentity(
        path=path,
        sha256=sha256,
        normalized_sha256=hashlib.sha256(normalized.tobytes(order="C")).hexdigest(),
        duration_seconds=normalized.size / sample_rate,
    )
