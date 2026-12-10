"""The four publications the crash tests stop at every effect: a render, a new voice, an overwrite and a delete; and
:func:`crashed_before`, which leaves one as a process killed just before a chosen effect would."""

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest
from fakes.crashing_disk import Crash, CrashingDisk
from helpers import MOCK_AUDIO, make_design_draft, save_voice

from voices.catalog import MAC
from voices.domain.contracts import OutputDraft
from voices.runtime_identity import RuntimeIdentity
from voices.store import publication
from voices.store.library_store import encode_wav, finalize_voice_record, list_voice_records
from voices.store.output_store import list_output_artifacts

PUBLICATION_ID = "job-7.2"  # Shaped like a job stage's id, <job>.<stage>.
VOICE_ID = "test_voice"
RENDER_TIMESTAMP = "20261210T120000Z"
NEW_AUDIO = np.linspace(-0.5, 0.5, 2400, dtype=np.float32)


def render_draft(text: str = "Hello from the publication test.") -> OutputDraft:
    return OutputDraft(
        voice_id=VOICE_ID,
        created_at="2026-12-10T12:00:00Z",
        language="English",
        base_model_id=MAC.pins["base"].model_id,
        base_model_revision=MAC.pins["base"].revision,
        runtime=RuntimeIdentity(
            python="test-python",
            executable="/test/python",
            platform="test-platform",
            voices_version="test-version",
            source_sha256="b" * 64,
            packages={"mlx-audio": "test-version"},
        ),
        text=text,
        reference_voice_id=VOICE_ID,
        reference_sha256="a" * 64,
        reference_text_sha256="c" * 64,
    )


@dataclass(frozen=True)
class Scenario:
    """One publication, the root it changes, and what readers of that root see."""

    name: str
    root_name: str
    prepare: Callable[[Path], None]
    act: Callable[[Path, bool], object]
    view: Callable[[Path], list[str]]

    def root(self, base: Path) -> Path:
        return base / self.root_name

    def fresh_copy(self, template: Path, destination: Path) -> Path:
        """Copy the prepared old state, so every run starts from the same disk."""
        shutil.copytree(template, destination, symlinks=True)
        return destination


def _render_prepare(base: Path) -> None:
    wav = encode_wav(np.full(1200, 0.25, dtype=np.float32), 24000)
    publication.publish_render(base / "outputs", render_draft("An earlier take."), wav, publication_id="earlier")


def _render_act(base: Path, keep_receipt: bool) -> object:
    wav = encode_wav(NEW_AUDIO, 24000)
    return publication.publish_render(
        base / "outputs", render_draft(), wav, publication_id=PUBLICATION_ID, keep_receipt=keep_receipt
    )


def _render_view(root: Path) -> list[str]:
    return [artifact.sidecar_path.name for artifact in list_output_artifacts(root, VOICE_ID)]


def _voice_act(*, overwrite: bool, reference_text: str) -> Callable[[Path, bool], object]:
    def act(base: Path, keep_receipt: bool) -> object:
        wav = encode_wav(NEW_AUDIO, 24000)
        record = finalize_voice_record(make_design_draft(VOICE_ID, reference_text=reference_text), wav)
        return publication.publish_voice(
            base / "library",
            record,
            wav,
            overwrite=overwrite,
            publication_id=PUBLICATION_ID,
            keep_receipt=keep_receipt,
        )

    return act


def prepared_generation(voice_id: str = VOICE_ID) -> str:
    """The generation of a voice the scenarios prepare, as a caller that read it names it to delete it."""
    draft = make_design_draft(voice_id, reference_text=f"Original {voice_id}.")
    return finalize_voice_record(draft, encode_wav(MOCK_AUDIO, 24000)).generation


def _library_with(*voice_ids: str) -> Callable[[Path], None]:
    def prepare(base: Path) -> None:
        for voice_id in voice_ids:
            save_voice(base / "library", make_design_draft(voice_id, reference_text=f"Original {voice_id}."))

    return prepare


def _delete_act(base: Path, keep_receipt: bool) -> object:
    return publication.delete_voice(
        base / "library",
        VOICE_ID,
        generation=prepared_generation(),
        publication_id=PUBLICATION_ID,
        keep_receipt=keep_receipt,
    )


def _library_view(root: Path) -> list[str]:
    return [f"{record.id}: {record.reference_text}" for record in list_voice_records(root)]


SCENARIOS = [
    Scenario("render", "outputs", _render_prepare, _render_act, _render_view),
    Scenario(
        "new_voice",
        "library",
        _library_with("other_voice"),
        _voice_act(overwrite=False, reference_text="A brand new voice."),
        _library_view,
    ),
    Scenario(
        "overwrite",
        "library",
        _library_with(VOICE_ID, "other_voice"),
        _voice_act(overwrite=True, reference_text="The replacement voice."),
        _library_view,
    ),
    Scenario("delete", "library", _library_with(VOICE_ID, "other_voice"), _delete_act, _library_view),
]


def crashed_before(
    name: str, tmp_path: Path, effect: tuple[str, ...], *, keep_receipt: bool = False, occurrence: int = 1
) -> Path:
    """Prepare a scenario's old state, kill its publication just before the ``occurrence``-th ``effect``, and return
    the root."""
    scenario = next(scenario for scenario in SCENARIOS if scenario.name == name)
    probe, base = tmp_path / "probe", tmp_path / "crashed"
    scenario.prepare(probe)
    with pytest.MonkeyPatch.context() as patch:
        disk = CrashingDisk(patch)
        scenario.act(probe, keep_receipt)
    scenario.prepare(base)
    at = [index for index, made in enumerate(disk.trace) if made == effect][occurrence - 1]
    with pytest.MonkeyPatch.context() as patch:
        CrashingDisk(patch, at + 1)
        with pytest.raises(Crash):
            scenario.act(base, keep_receipt)
    return scenario.root(base)
