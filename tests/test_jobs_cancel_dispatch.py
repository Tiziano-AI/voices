"""A person's cancel and the engine: once the cancel returned, no engine call of that job starts.

Every stage enters the engine through its attempt's latch. A cancel while the stage still prepares (reading and
checking its inputs) is refused there, for every kind of job, so the engine never sees it. A call permitted just
before the cancel is under way: on the Mac it runs to its end and its take is discarded, never published.
"""

import hashlib

import pytest
from fakes.engine import FakeEngine
from fakes.lane import at_permission
from helpers import MOCK_AUDIO, seed_voice
from job_scenarios import DESIGN, PREVIEW, RENDER, drain, runner, take
from spark_client_rig import PCM, wav_bytes

from voices.catalog import MAC
from voices.jobs.latch import Dispatch
from voices.jobs.recognition import AlignJob, TranscribeJob
from voices.jobs.review import ReviewJob
from voices.jobs.stage_runner import StageRunner
from voices.jobs.stages import JobRequest
from voices.jobs.store import sha256
from voices.store.library_store import list_voice_records
from voices.store.output_store import list_output_artifacts

TAKE = take(0.25)
CLIP = wav_bytes(PCM, 16_000)
REVIEW = ReviewJob(take_sha256=sha256(TAKE), duration_seconds=1.0, language="English", fallback_name="Take")
HEARD = {"audio_name": "clip.wav", "audio_sha256": "0" * 64, "input_sha256": hashlib.sha256(CLIP).hexdigest()}
TRANSCRIBE = TranscribeJob(**HEARD, language="English", model_revision=MAC.pins["asr"].revision)
ALIGN = AlignJob(**HEARD, language="English", text="Hello there.")
# Each kind, the file it is sent with, and the engine call its stages make.
KINDS: dict[str, tuple[JobRequest, bytes | None, str]] = {
    "render": (RENDER, None, "speak"),
    "preview": (PREVIEW, None, "speak"),
    "design": (DESIGN, None, "design"),
    "clone review": (REVIEW, TAKE, "recognize"),
    "transcription": (TRANSCRIBE, CLIP, "recognize"),
    "alignment": (ALIGN, CLIP, "align"),
}


@pytest.fixture
def library(tmp_path, monkeypatch):
    seed_voice(tmp_path / "library", "test_voice")
    seed_voice(tmp_path / "library", "second_voice")
    monkeypatch.setattr("voices.workflow.clone_voice.convert_to_reference_audio", lambda *_args: MOCK_AUDIO)
    return tmp_path / "library"


def published(tmp_path) -> tuple[list[object], list[object]]:
    """The renders and the voices the jobs published."""
    return list_output_artifacts(tmp_path / "outputs", "test_voice"), [
        record.voice_id
        for record in list_voice_records(tmp_path / "library")
        if record.id not in ("test_voice", "second_voice")
    ]


@pytest.mark.parametrize("kind", KINDS)
def test_a_cancel_while_a_stage_prepares_starts_no_engine_call_of_any_kind(tmp_path, library, monkeypatch, kind):
    request, attachment, operation = KINDS[kind]
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    job = jobs.submit(request, client_key=kind.replace(" ", "-"), attachment=attachment)
    at_permission(monkeypatch, before=lambda: jobs.cancel(job.id) and None)  # Inputs read, the engine not entered.

    drain(jobs)

    ended = jobs.get(job.id)
    assert ended.state == "cancelled"
    assert {stage.state for stage in ended.stages} == {"cancelled"}
    assert engine.arguments(operation) == [] and engine.calls == []
    assert published(tmp_path) == ([], [])


def test_cancel_before_dispatch(tmp_path, monkeypatch):
    """The cold read's case: a cancel just after the stage is recorded running starts no engine call."""
    seed_voice(tmp_path / "library")
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    job = jobs.submit(RENDER, client_key="one")
    started = StageRunner._started

    def cancel_after_running(self, attempt):
        marked = started(self, attempt)
        assert marked
        assert jobs.cancel(job.id).cancel_requested
        return marked

    monkeypatch.setattr(StageRunner, "_started", cancel_after_running)
    drain(jobs)
    assert jobs.get(job.id).state == "cancelled"
    assert len(engine.arguments("speak")) == 0


def test_a_cancel_just_after_permission_lets_the_mac_call_finish_and_discards_its_take(tmp_path, library, monkeypatch):
    engine = FakeEngine()
    jobs = runner(tmp_path, engine)
    job = jobs.submit(RENDER, client_key="render")
    permitted: list[Dispatch] = []

    def cancel_once_permitted(dispatch: Dispatch | None) -> None:
        if dispatch is not None and not permitted:
            permitted.append(dispatch)
            assert jobs.cancel(job.id).cancel_requested

    at_permission(monkeypatch, after=cancel_once_permitted)
    drain(jobs)

    ended = jobs.get(job.id)
    assert (ended.state, ended.stages[0].state, ended.stages[0].output_sha256) == ("cancelled", "cancelled", None)
    assert len(engine.arguments("speak")) == 1, "Permitted before the cancel: the call under way ran to its end."
    assert published(tmp_path) == ([], [])
    assert sorted(path.name for path in (tmp_path / "jobs" / job.id).iterdir()) == ["job.json"]


def test_a_cancel_between_a_designs_voices_refuses_the_next_ones_engine_call(tmp_path, library, monkeypatch):
    def design_then_cancel(**_: object):
        jobs.cancel(job.id)  # During the first voice's call: it runs on, and no later call starts.
        return engine.audio()

    engine = FakeEngine(design=design_then_cancel)
    jobs = runner(tmp_path, engine)
    job = jobs.submit(DESIGN, client_key="design")
    drain(jobs)

    ended = jobs.get(job.id)
    assert [stage.state for stage in ended.stages] == ["cancelled", "cancelled"]
    assert len(engine.arguments("design")) == 1
    assert published(tmp_path) == ([], [])
