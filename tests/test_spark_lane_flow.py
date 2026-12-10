"""The DGX Spark lane's ordinary life against the stand-in host and real worker children on the fake engines:
record, ask, start, bind, open, load, call, and give the GPU back once the queue is idle."""

import hashlib
import json
import re
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from spark_lane_rig import BOOT, Reports, Rig, alive, attempt, eventually, watch_releases

from voices.catalog import SPARK
from voices.domain.errors import EngineStoppedError, GenerationError, MissingDependencyError
from voices.jobs.kind import StageContext
from voices.jobs.lane import LaneInterruption
from voices.jobs.recognition import AlignJob, capture_heard
from voices.runtime_identity import RuntimeIdentity
from voices.spark.worker_engine import WorkerEngine
from voices.spark.worker_root import prepare_root


def test_a_job_gets_a_worker_under_a_recorded_grant_and_the_idle_queue_gives_it_back(rig: Rig):
    releases = watch_releases(rig)
    lane = rig.lane()
    engine = WorkerEngine(lane)
    reports = Reports()
    job = attempt("design", reports=reports)

    lane.ensure_worker(job)

    grant = json.loads((rig.state.spark / "grant.json").read_text())
    assert grant["boot_id"] == BOOT and grant["grant"].startswith("voices-")
    assert [call["operation"] for call in rig.calls()] == ["reserve", "bind", "status"]  # Status after the load.
    assert rig.host.slot is not None and rig.host.slot["bound"] is True
    assert [event["event"] for event in rig.engine_events()] == ["imported", "opened", "load"]
    load = rig.engine_events()[2]
    assert (load["role"], load["revision"], load["loop"]) == ("design", SPARK.pins["design"].revision, "faster")
    assert reports.codes == ["loading_model", "loading_model"]
    assert lane.phase == "bound"

    audio = lane.call(job, lambda: engine.design(text="Hello.", instruct="Warm.", language="English"))

    assert audio.sample_rate == 24_000 and audio.samples.dtype == np.float32 and len(audio.samples) == 2_400
    assert audio.runtime.source_scope == "dgx-worker-source-at-execution"
    assert audio.runtime.packages == {"fake-torch": "0.0"}
    compute = audio.runtime.compute  # Which call, checkpoint, CUDA, device and engine made it, and the engine's facts.
    assert compute is not None and re.fullmatch("[0-9a-f]{32}", compute.invocation)
    assert (compute.model_id, compute.model_revision) == SPARK.pins["design"]
    assert compute.image == Path(sys.executable).parent.parent.name  # The engine folder its interpreter is in.
    assert compute.cuda == {"cuda_compiled": "fake", "device": "fake device"} and compute.controls == {"fake": True}
    assert RuntimeIdentity.model_validate_json(audio.runtime.model_dump_json()) == audio.runtime
    assert list((rig.root / "calls").iterdir()) == []

    lane.idle()
    eventually(lambda: lane.phase == "idle")
    assert not rig.recorded()
    assert rig.host.slot is None
    assert releases == [[]]  # The worker was reaped before the one release.
    assert rig.host.acquired == [{"owner": "voices", "grant": grant["grant"], "at": rig.host.now}]


def test_the_engine_names_its_checkpoints_without_a_worker(rig: Rig):
    lane = rig.lane()
    engine = WorkerEngine(lane)
    assert engine.model("base") == SPARK.model("base")
    assert rig.calls() == [] and not rig.recorded()


def test_each_call_runs_on_the_worker_with_its_inputs_and_checked_outputs(rig: Rig):
    lane = rig.lane()
    engine = WorkerEngine(lane)
    job = attempt("base", "asr", "align")
    lane.ensure_worker(job)
    reference = b"RIFF fake reference bytes"
    audio16k = np.linspace(-0.5, 0.5, 16_000, dtype=np.float32)

    def calls() -> tuple[object, ...]:
        spoken = engine.speak(
            text="Say this.", language="Italian", reference_audio=reference, reference_text="Words.",
            revision=SPARK.pins["base"].revision,
        )  # fmt: skip
        heard = engine.recognize(audio16k=audio16k, language="English", revision=SPARK.pins["asr"].revision)
        aligner = SPARK.pins["align"].revision
        placed = engine.align(audio16k=audio16k, text="one two", language="English", revision=aligner)
        return spoken, heard, placed

    spoken, heard, placed = lane.call(job, calls)

    assert [event["role"] for event in rig.engine_events() if event["event"] == "load"] == ["base", "asr", "align"]
    clone = next(event for event in rig.engine_events() if event["event"] == "clone")
    assert clone["ref_read_sha256"] == hashlib.sha256(reference).hexdigest()
    assert heard.draft.transcript == "Fake words from 16000." and heard.draft.duration_seconds == 1.0
    assert [(word.text, word.start, word.end) for word in placed.words] == [("one", 0.0, 0.5), ("two", 0.5, 1.0)]
    assert len(spoken.samples) == 2_400
    assert list((rig.root / "calls").iterdir()) == []
    computes = [result.runtime.compute for result in (spoken, heard, placed)]
    assert [(compute.model_id, compute.model_revision) for compute in computes if compute] == [
        SPARK.pins[role] for role in ("base", "asr", "align")
    ]
    assert len({compute.invocation for compute in computes if compute}) == 3  # One per call.


@pytest.mark.parametrize(("language", "splitter"), [("Japanese", "nagisa"), ("Korean", "soynlp")])
def test_japanese_and_korean_alignment_are_refused_at_submit_before_any_worker_or_model(rig: Rig, language, splitter):
    engine = WorkerEngine(rig.lane())
    audio = b"decoded wav"
    job = AlignJob(input_sha256=hashlib.sha256(audio).hexdigest(), audio_name="a.wav", audio_sha256="0" * 64,
                   language=language, text="a")  # fmt: skip
    with pytest.raises(MissingDependencyError, match=splitter):
        capture_heard(job, audio, StageContext(engine, rig.root / "library", rig.root / "outputs"))
    with pytest.raises(MissingDependencyError, match=splitter):  # The engine asks again at call time.
        engine.align(audio16k=np.zeros(16, np.float32), text="a", language=language, revision="0" * 40)
    assert rig.calls() == [] and rig.engine_events() == []


@pytest.mark.parametrize("fault", [{"raise": "output_refused"}, {"output": "nan_samples"}])
def test_a_refused_or_unusable_result_fails_the_call_and_keeps_the_worker(rig: Rig, fault: dict[str, object]):
    rig.plan(faults={"design": fault})
    lane = rig.lane()
    engine = WorkerEngine(lane)
    job = attempt("design")
    lane.ensure_worker(job)
    with pytest.raises(GenerationError):
        lane.call(job, lambda: engine.design(text="Hello.", instruct="Warm.", language="English"))
    assert lane.phase == "bound"
    assert list((rig.root / "calls").iterdir()) == []


def test_cancelling_a_running_call_ends_the_worker_and_gives_the_grant_back(rig: Rig):
    rig.plan(faults={"design": {"sleep": 30}})
    releases = watch_releases(rig)
    lane = rig.lane()
    engine = WorkerEngine(lane)
    job = attempt("design")
    lane.ensure_worker(job)
    pid = int(rig.calls("bind")[0]["args"][-2])
    threading.Timer(0.3, lambda: job.cancel()()).start()

    with pytest.raises(EngineStoppedError, match="cancelled"):
        lane.call(job, lambda: engine.design(text="Hello.", instruct="Warm.", language="English"))

    assert not alive(pid)
    eventually(lambda: lane.phase == "idle")
    assert releases == [[]] and not rig.recorded()


def test_memory_pressure_mid_call_ends_the_worker_and_requeues_the_job(rig: Rig):
    rig.plan(faults={"design": {"sleep": 30}})
    lane = rig.lane()
    engine = WorkerEngine(lane)
    job = attempt("design")
    lane.ensure_worker(job)

    def swap() -> None:
        rig.memory.swapped_out += 1

    threading.Timer(0.3, swap).start()
    with pytest.raises(LaneInterruption) as interruption:
        lane.call(job, lambda: engine.design(text="Hello.", instruct="Warm.", language="English"))

    assert interruption.value.code == "memory_short"
    assert "swapping" in interruption.value.text
    eventually(lambda: lane.phase == "idle")
    assert rig.asks_after[-1] == (10.0, 20.0)


def test_a_cancel_while_waiting_for_the_gpu_ends_the_wait_and_settles_the_grant(rig: Rig):
    rig.host.claim("local-image")
    lane = rig.lane()
    job = attempt("design")

    def cancel(call: dict[str, object]) -> None:
        if call["operation"] == "reserve":
            job.cancel()()

    rig.host.after_call = cancel
    with pytest.raises(EngineStoppedError):
        lane.ensure_worker(job)
    eventually(lambda: lane.phase == "idle")
    assert [call["operation"] for call in rig.calls()] == ["reserve", "status", "release"]
    assert not rig.recorded()


def test_a_service_stopping_while_a_job_waits_for_the_gpu_puts_it_back_and_takes_no_other(rig: Rig):
    rig.host.claim("local-image")
    lane = rig.lane()
    job = attempt("design")
    rig.host.after_call = lambda call: lane.stop() if call["operation"] == "reserve" else None

    with pytest.raises(LaneInterruption) as interruption:
        lane.ensure_worker(job)
    with pytest.raises(LaneInterruption) as next_one:
        lane.ensure_worker(attempt("design"))

    assert (interruption.value.code, next_one.value.code) == ("service_restarted", "service_restarted")
    assert "Voices service is stopping" in interruption.value.text
    eventually(lambda: lane.phase == "idle")
    assert [call["operation"] for call in rig.calls()] == ["reserve", "status", "release"]
    assert not rig.recorded()


def test_each_worker_starts_without_what_an_earlier_one_left_in_calls_refs_and_tmp(rig: Rig):
    rig.take_lock()
    prepare_root(rig.root)
    for folder in ("calls", "refs", "tmp", "home", "cache"):
        (rig.root / folder / "left").mkdir(mode=0o700)
        (rig.root / folder / "left" / "inside").write_bytes(b"x")
        (rig.root / folder / "file").write_bytes(b"x")
    worker = rig.setup().start()
    try:
        assert [list((rig.root / folder).iterdir()) for folder in ("calls", "refs", "tmp")] == [[], [], []]
        for folder in ("home", "cache"):  # The engine's own home and caches stay, as they would across restarts.
            assert sorted(path.name for path in (rig.root / folder).iterdir()) == ["file", "left"]
    finally:
        worker.stop(time.monotonic() + 5)
