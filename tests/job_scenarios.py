"""Job runners on temporary folders, the requests the job tests submit, and engines whose takes can be told apart."""

from datetime import timedelta
from pathlib import Path

import numpy as np
from fakes.clock import FakeClock
from fakes.engine import FAKE_SAMPLE_RATE, FakeEngine
from fakes.lane import FakeLane

from voices.jobs.kind import StageContext
from voices.jobs.runner import KEEP_ENDED, JobRunner
from voices.jobs.stages import DesignJob, DesignRow, PreviewJob, RenderJob
from voices.jobs.store import JobStore
from voices.jobs.takes import JobLimits
from voices.store.library_store import encode_wav

RENDER = RenderJob(voice_id="test_voice", text="Hello from the queue.")
PREVIEW = PreviewJob(voice_ids=("test_voice", "second_voice"), text="One line, two voices.")
DESIGN = DesignJob(
    rows=(
        DesignRow(voice_id="warm_narrator", instruct="A warm, slow narrator.", text="Hello there.", language="English"),
        DesignRow(voice_id="bright_host", instruct="A bright radio host.", text="Good morning.", language="English"),
    )
)


def runner(
    base: Path,
    engine: FakeEngine,
    *,
    lane: FakeLane | None = None,
    clock: FakeClock | None = None,
    keep: timedelta = KEEP_ENDED,
    limits: JobLimits = JobLimits(),
) -> JobRunner:
    """A runner whose jobs, library and outputs live under ``base``: what a Studio or the service would build."""
    context = StageContext(engine, base / "library", base / "outputs")
    return JobRunner(JobStore(base / "jobs"), context, lane, clock or FakeClock(), keep=keep, limits=limits)


def drain(jobs: JobRunner) -> int:
    """Run every stage the queue holds, on this thread; return how many steps it took."""
    steps = 0
    while jobs.step():
        steps += 1
    return steps


def samples(level: float) -> np.ndarray:
    return np.full(2400, level, dtype=np.float32)


def take(level: float) -> bytes:
    """The WAV a :func:`speaking` engine's call at ``level`` becomes."""
    return encode_wav(samples(level), FAKE_SAMPLE_RATE)


def speaking(level: float) -> FakeEngine:
    """An engine whose every take is a constant ``level``, so a published WAV shows which engine made it."""
    engine = FakeEngine()
    engine.handlers["speak"] = lambda **_: engine.audio(samples(level))
    engine.handlers["design"] = lambda **_: engine.audio(samples(level))
    return engine
