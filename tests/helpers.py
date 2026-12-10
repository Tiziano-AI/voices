import tomllib
from pathlib import Path

import numpy as np
from packaging.markers import Marker

from voices.catalog import MAC
from voices.domain.contracts import (
    ClonedVoiceSource,
    DesignVoiceSource,
    VoiceDraft,
    VoiceRecord,
)
from voices.store import publication
from voices.store.library_store import encode_wav, finalize_voice_record

MOCK_AUDIO = np.zeros(2400, dtype=np.float32)
LONG_MOCK_AUDIO = np.zeros(96000, dtype=np.float32)
REPO_ROOT = Path(__file__).resolve().parent.parent
# Marker values of each home's interpreter, as uv.lock's environments name them.
HOME_ENVIRONMENTS = {
    "mac": {"sys_platform": "darwin", "platform_machine": "arm64", "platform_system": "Darwin"},
    "spark": {"sys_platform": "linux", "platform_machine": "aarch64", "platform_system": "Linux"},
}


def runtime_closure(home: str) -> frozenset[str]:
    """Return the distributions uv.lock installs with `voices` on one home, without the development group."""
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
    packages = {package["name"]: package for package in lock["package"]}
    environment = {
        "os_name": "posix",
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "python_version": "3.15",
        "python_full_version": "3.15.2",
        "extra": "",
        **HOME_ENVIRONMENTS[home],
    }
    seen: set[tuple[str, str | None]] = set()
    pending: list[tuple[str, str | None]] = [("voices", None)]
    while pending:
        name, extra = pending.pop()
        if (name, extra) in seen:
            continue
        seen.add((name, extra))
        package = packages[name]
        edges = package.get("dependencies", []) if extra is None else package["optional-dependencies"][extra]
        for edge in edges:
            if "marker" in edge and not Marker(edge["marker"]).evaluate(environment):
                continue
            pending.append((edge["name"], None))
            pending.extend((edge["name"], wanted) for wanted in edge.get("extra", ()))
    return frozenset(name for name, _ in seen if name != "voices")


def make_design_draft(
    voice_id: str = "test_voice",
    *,
    name: str = "Test Voice",
    created_at: str = "2026-04-08T12:00:00Z",
    language: str = "English",
    instruct: str = "Low narrator",
    reference_text: str = "Hello world.",
) -> VoiceDraft:
    return VoiceDraft(
        id=voice_id,
        name=name,
        created_at=created_at,
        language=language,
        base_model_id=MAC.pins["base"].model_id,
        reference_text=reference_text,
        source=DesignVoiceSource(
            kind="design",
            model_id=MAC.pins["design"].model_id,
            instruct=instruct,
        ),
    )


def make_clone_draft(
    voice_id: str = "test_voice",
    *,
    name: str = "Test Voice",
    created_at: str = "2026-04-08T12:00:00Z",
    language: str = "English",
    reference_text: str = "Hello world.",
) -> VoiceDraft:
    return VoiceDraft(
        id=voice_id,
        name=name,
        created_at=created_at,
        language=language,
        base_model_id=MAC.pins["base"].model_id,
        reference_text=reference_text,
        source=ClonedVoiceSource(kind="clone"),
    )


def make_design_record(voice_id: str = "test_voice") -> VoiceRecord:
    return VoiceRecord(
        schema_version=2,
        id=voice_id,
        name="Test Voice",
        created_at="2026-04-08T12:00:00Z",
        language="English",
        base_model_id=MAC.pins["base"].model_id,
        reference_text="Hello world.",
        reference_sha256="a" * 64,
        source=DesignVoiceSource(
            kind="design",
            model_id=MAC.pins["design"].model_id,
            instruct="Low narrator",
        ),
    )


def save_voice(
    lib: Path, draft: VoiceDraft, audio: np.ndarray = MOCK_AUDIO, sample_rate: int = 24000, *, overwrite: bool = False
) -> VoiceRecord:
    """Publish one voice from a draft and audio, as the design and clone workflows do."""
    wav = encode_wav(audio, sample_rate)
    record = finalize_voice_record(draft, wav)
    return publication.publish_voice(
        lib, record, wav, overwrite=overwrite, publication_id=publication.new_publication_id()
    )


def seed_voice(lib: Path, voice_id: str = "test_voice") -> VoiceRecord:
    """Create a design voice on disk without invoking a model."""
    return save_voice(lib, make_design_draft(voice_id))


def seed_clone_voice(lib: Path, voice_id: str = "test_voice") -> VoiceRecord:
    """Create a cloned voice on disk without invoking ffmpeg."""
    return save_voice(lib, make_clone_draft(voice_id))
