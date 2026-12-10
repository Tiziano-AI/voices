"""The engine seam: each home's pinned checkpoints, the Mac's MLX engine, and what workflows record through it."""

import ast
import inspect
import json
from types import MappingProxyType
from unittest.mock import MagicMock

import numpy as np
import pytest
from fakes.engine import FakeEngine, repinned
from helpers import MOCK_AUDIO, REPO_ROOT
from mlx_audio.stt.models.base import STTOutput
from mlx_audio.stt.models.qwen3_forced_aligner import ForcedAlignItem, ForcedAlignResult
from typer.testing import CliRunner

from voices import cli_json, engines
from voices.adapter import mlx_align, mlx_engine, mlx_qwen, mlx_runtime, mlx_stt
from voices.adapter.mlx_engine import MlxEngine
from voices.catalog import MAC, SPARK, Catalogue, catalogue
from voices.cli import app
from voices.compute import DGX_MODELS
from voices.domain.create_contracts import TranscriptionDraft
from voices.domain.engine_contracts import ROLES, Engine, ModelPin
from voices.domain.errors import InvalidInputError, MissingDependencyError
from voices.runtime_identity import RuntimeIdentity
from voices.store.library_store import load_voice_record, write_wav
from voices.workflow import clone_voice

IDENTITY = RuntimeIdentity(
    python="seam-python",
    executable="/seam/python",
    platform="seam-platform",
    voices_version="seam-version",
    source_sha256="d" * 64,
    packages={"mlx-audio": "seam-version"},
)
# Every role at a checkpoint no real catalogue names, so a result proves which catalogue the engine read.
OWN = Catalogue(
    pins=MappingProxyType({role: ModelPin(f"seam/{role}", f"{index}" * 40) for index, role in enumerate(ROLES, 1)}),
    other_revisions=True,
)
ADAPTERS = {
    "design": "design_reference_audio",
    "base": "synthesize_reference_voice",
    "asr": "transcribe_audio",
    "align": "align_audio",
}


@pytest.fixture
def reference_wav(tmp_path) -> bytes:
    path = tmp_path / "reference.wav"
    write_wav(path, MOCK_AUDIO, 24000)
    return path.read_bytes()


def run(engine: MlxEngine, role: str, reference_wav: bytes, revision: str | None = None) -> object:
    """Call the engine operation that serves one role, with the role's pin unless a revision is named."""
    audio16k = np.zeros(16000, dtype=np.float32)
    selected = revision or engine.model(role).revision
    if role == "design":
        return engine.design(text="Hello.", instruct="A ferry deckhand.", language="English")
    if role == "base":
        return engine.speak(
            text="Hello.", language="English", reference_audio=reference_wav, reference_text="Hi.", revision=selected
        )
    if role == "asr":
        return engine.recognize(audio16k=audio16k, language="English", revision=selected)
    return engine.align(audio16k=audio16k, text="Hello there.", language="English", revision=selected)


@pytest.mark.parametrize("role", ROLES)
def test_each_operation_runs_its_catalogue_checkpoint_after_observing_runtime(monkeypatch, reference_wav, role):
    events: list[object] = []

    def observe() -> RuntimeIdentity:
        events.append("runtime")
        return IDENTITY

    def adapter(*args: object, **kwargs: object) -> object:
        model_id = kwargs["model_id"]
        revision = kwargs.get("model_revision", args[3] if len(args) > 3 else None)
        events.append((model_id, revision))
        if role in {"design", "base"}:
            return MOCK_AUDIO, 24000
        if role == "asr":
            return TranscriptionDraft(transcript="Heard.", language="English", duration_seconds=1.0, segments=[])
        return []

    monkeypatch.setattr(mlx_engine, "get_runtime_identity", observe)
    monkeypatch.setattr(mlx_engine, ADAPTERS[role], adapter)
    result = run(MlxEngine(OWN), role, reference_wav)

    assert events == ["runtime", tuple(OWN.pins[role])]
    assert result.runtime is IDENTITY


@pytest.mark.parametrize("role", ["base", "asr", "align"])
def test_a_named_commit_reaches_the_adapter_and_a_pinned_only_home_refuses_it_before_any_work(
    monkeypatch, reference_wav, role
):
    other = "e" * 40
    seen = []
    monkeypatch.setattr(mlx_engine, "get_runtime_identity", lambda: IDENTITY)
    monkeypatch.setattr(
        mlx_engine,
        ADAPTERS[role],
        lambda *args, **kwargs: (
            seen.append(kwargs.get("model_revision", args[3] if len(args) > 3 else None))
            or ((MOCK_AUDIO, 24000) if role == "base" else MagicMock() if role == "asr" else [])
        ),
    )
    run(MlxEngine(MAC), role, reference_wav, revision=other.upper())
    assert seen == [other]

    observe = MagicMock(side_effect=AssertionError("refused before runtime observation"))
    monkeypatch.setattr(mlx_engine, "get_runtime_identity", observe)
    pinned_only = Catalogue(pins=MAC.pins, other_revisions=False)
    with pytest.raises(InvalidInputError, match=f"only its pinned {role} checkpoint"):
        run(MlxEngine(pinned_only), role, reference_wav, revision=other)
    observe.assert_not_called()
    assert seen == [other]


def test_catalogues_hold_full_lowercase_commits_and_the_spark_serves_the_retained_upstream_checkpoints():
    for home in ("mac", "spark"):
        pins = catalogue(home).pins
        assert set(pins) == set(ROLES)
        for pin in pins.values():
            assert len(pin.revision) == 40 and pin.revision == pin.revision.lower()
            int(pin.revision, 16)
    assert {role: tuple(pin) for role, pin in SPARK.pins.items()} == DGX_MODELS
    assert all(pin.model_id.startswith("mlx-community/") for pin in MAC.pins.values())
    assert (MAC.other_revisions, SPARK.other_revisions) == (True, False)


def test_the_spark_accepts_its_own_pin_and_refuses_any_other_or_malformed_commit():
    pin = SPARK.pins["base"]
    assert SPARK.model("base") == SPARK.model("base", pin.revision.upper()) == pin
    with pytest.raises(InvalidInputError, match=f"revision {pin.revision}"):
        SPARK.model("base", "a" * 40)
    for catalog in (MAC, SPARK):
        with pytest.raises(InvalidInputError):
            catalog.model("asr", "main")


def test_home_engine_is_mlx_on_the_mac_and_refused_on_a_spark(monkeypatch):
    monkeypatch.setattr(engines, "current_home", lambda: "mac")
    engine = engines.home_engine()
    assert isinstance(engine, MlxEngine) and engine.model("design") == MAC.pins["design"]
    monkeypatch.setattr(engines, "current_home", lambda: "spark")
    with pytest.raises(MissingDependencyError, match="no in-process speech engine"):
        engines.home_engine()


@pytest.mark.parametrize("role", ROLES)
def test_every_mlx_operation_finishes_generation_under_the_runtime_lock(monkeypatch, reference_wav, role):
    """Through the engine, the adapter holds the lock from load to the generator's final cleanup."""
    finished = []
    runtime = MagicMock()
    runtime.sample_rate = 24000

    def chunks(**_kwargs: object):
        assert mlx_runtime._runtime_lock.locked()
        yield MagicMock(audio=MOCK_AUDIO)
        assert mlx_runtime._runtime_lock.locked()
        finished.append(role)

    def recognize(*_args: object, **_kwargs: object) -> STTOutput:
        assert mlx_runtime._runtime_lock.locked()
        finished.append(role)
        return STTOutput(text="Heard.", segments=[], language="English")

    def align(**_kwargs: object) -> ForcedAlignResult:
        assert mlx_runtime._runtime_lock.locked()
        finished.append(role)
        return ForcedAlignResult([ForcedAlignItem("Hello", 0.0, 0.4), ForcedAlignItem("there.", 0.4, 0.9)])

    runtime.generate_voice_design.side_effect = chunks
    runtime.generate.side_effect = {"base": chunks, "asr": recognize, "align": align}.get(role)
    adapter = {"design": mlx_qwen, "base": mlx_qwen, "asr": mlx_stt, "align": mlx_align}[role]
    monkeypatch.setattr(adapter, "_get_runtime", lambda *_checkpoint: runtime)
    monkeypatch.setattr(mlx_engine, "get_runtime_identity", lambda: IDENTITY)

    result = run(MlxEngine(), role, reference_wav)

    assert finished == [role]
    assert not mlx_runtime._runtime_lock.locked()
    assert result.runtime is IDENTITY


def test_only_the_mac_engine_reaches_the_mlx_generation_adapters():
    adapters = {"voices.adapter.mlx_qwen", "voices.adapter.mlx_stt", "voices.adapter.mlx_align"}
    importers = set()
    for path in [*(REPO_ROOT / "src").rglob("*.py"), *(REPO_ROOT / "devtools").rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module:
                names = {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
            elif isinstance(node, ast.Import):
                names = {alias.name for alias in node.names}
            else:
                continue
            if names & adapters:
                importers.add(path.relative_to(REPO_ROOT).as_posix())
    assert importers == {"src/voices/adapter/mlx_engine.py"}


def test_the_fake_engine_keeps_the_protocol_signatures():
    for name in ("model", "design", "speak", "recognize", "align"):
        expected = inspect.signature(getattr(Engine, name))
        assert inspect.signature(getattr(FakeEngine, name)) == expected, name
        assert inspect.signature(getattr(MlxEngine, name)) == expected, name


def test_a_designed_voice_records_the_voicedesign_commit_and_the_runtime_observed_before_generation(
    tmp_path, monkeypatch
):
    library = tmp_path / "voices"
    late = IDENTITY.model_copy(update={"source_sha256": "e" * 64})

    def design(**kwargs: object):
        assert (kwargs["model_id"], kwargs["model_revision"]) == tuple(MAC.pins["design"])
        monkeypatch.setattr(mlx_engine, "get_runtime_identity", lambda: late)
        return MOCK_AUDIO, 24000

    monkeypatch.setattr(cli_json, "home_engine", MlxEngine)
    monkeypatch.setattr(mlx_engine, "get_runtime_identity", lambda: IDENTITY)
    monkeypatch.setattr(mlx_engine, "design_reference_audio", design)
    arguments = ["--json", "design", "--id", "pilot", "--instruct", "A pilot.", "--text", "Red buoys."]
    result = CliRunner().invoke(app, [*arguments, "--library", str(library)])

    assert result.exit_code == 0, result.output
    source = json.loads((library / "pilot" / "voice.json").read_text(encoding="utf-8"))["source"]
    assert source == {
        "kind": "design",
        "model_id": MAC.pins["design"].model_id,
        "instruct": "A pilot.",
        "model_revision": MAC.pins["design"].revision,
        "runtime": IDENTITY.model_dump(mode="json"),
    }
    assert load_voice_record(library, "pilot").base_model_id == MAC.pins["base"].model_id


@pytest.mark.parametrize(
    ("engine", "base_model_id"),
    [
        (FakeEngine(), "mlx-community/Qwen3-TTS-12Hz-1.7B-Base-bf16"),
        (FakeEngine(repinned("base", model_id="Qwen/Qwen3-TTS-12Hz-1.7B-Base")), "Qwen/Qwen3-TTS-12Hz-1.7B-Base"),
    ],
    ids=["mac", "another-home"],
)
def test_a_cloned_voice_names_the_base_its_home_speaks_with(tmp_path, monkeypatch, engine, base_model_id):
    monkeypatch.setattr(clone_voice, "convert_to_reference_audio", lambda *_args: MOCK_AUDIO)
    record = clone_voice.clone_reference_voice(
        voice_id="harbour",
        name=None,
        audio_path=tmp_path / "take.wav",
        transcript="Red buoys.",
        language="English",
        library=tmp_path / "voices",
        overwrite=False,
        engine=engine,
    )
    assert record.base_model_id == base_model_id
    assert engine.calls == []


def test_the_studio_offers_the_base_checkpoint_of_its_engine(tmp_path):
    from fastapi.testclient import TestClient

    from voices.edge.app import create_edge_app

    engine = FakeEngine(repinned("base", model_id="seam/base", revision="9" * 40))
    studio = create_edge_app(
        library=tmp_path / "voices", out_dir=tmp_path / "outputs", engine=engine, job_root=tmp_path / "jobs"
    )
    with TestClient(studio, base_url="http://127.0.0.1:8765") as client:
        config = client.get("/api/ui-config").json()
    assert (config["base_model_id"], config["base_model_revision"]) == ("seam/base", "9" * 40)
