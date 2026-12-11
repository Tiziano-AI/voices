import os
from pathlib import Path

from voices.domain.contracts import DEFAULT_LANGUAGE_LABEL

ALIGNER_SAMPLE_RATE = 16_000

DEFAULT_LIBRARY = Path.home() / ".voices"
DEFAULT_OUTPUT_DIR = Path("./outputs")
OUT_DIR_HELP = "Output directory on a Mac; a DGX Spark uses only its service's outputs."
DEFAULT_LANGUAGE = DEFAULT_LANGUAGE_LABEL
FALLBACK_SAMPLE_RATE = 24_000
STT_SAMPLE_RATE = 16_000
GUIDED_RECORD_TARGET_SECONDS = 30.0
FREE_RECORD_MINIMUM_SECONDS = 3.0
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_CONCURRENT_UPLOADS = 2
# Every studio upload in progress reserves its worst case here before its body is read: one full upload fits.
MAX_UPLOAD_SPOOL_BYTES = 256 * 1024 * 1024
MAX_UPLOAD_AUDIO_SECONDS = 600.0
UPLOAD_DECODE_TIMEOUT_SECONDS = 60.0


def get_library_path(cli_override: Path | None = None) -> Path:
    """Return the canonical effective library root from CLI override, env, or product default."""
    if cli_override is not None:
        selected = cli_override
    else:
        env = os.environ.get("VOICES_LIBRARY")
        selected = Path(env) if env else DEFAULT_LIBRARY
    return selected.expanduser().resolve(strict=False)
