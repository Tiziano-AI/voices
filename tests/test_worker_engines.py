"""The DGX Spark worker's engine, `voices/spark_worker/engines.py`, against stand-ins for Torch and the model
libraries that record every call (`fakes/engine_libraries.py`): what loads in which order, the exact arguments of
each call, which talker cache a line gets, what a result records and what is refused. No Torch, CUDA, model or audio
device is involved, so what the real libraries do with these calls only a run on the Spark can show."""

from types import SimpleNamespace

import numpy as np
import pytest
from fakes.engine_libraries import BF16, EOS, TIMESTAMP, UPSAMPLE, AcceleratorError, Line, OutOfMemoryError, install
from worker_child import GRANT

from voices.spark.engine_env import canonical, shipped_lock
from voices.spark_worker import engines, protocol

SNAPSHOT = "/hub/models--Qwen--Qwen3-TTS/snapshots/" + "a" * 40
ON_THE_CPU = {"device_map": "cpu", "dtype": BF16, "attn_implementation": "sdpa", "local_files_only": True}
TALKER = {"do_sample": True, "temperature": 0.9, "top_k": 50, "top_p": 1.0, "repetition_penalty": 1.05}
SUBTALKER = {"do_sample": True, "temperature": 0.9, "top_k": 50, "top_p": 1.0}
STOCK_SUBTALKER = {f"subtalker_{'dosample' if key == 'do_sample' else key}": v for key, v in SUBTALKER.items()}
CONTROLS = {
    "dtype": "bfloat16",
    "attention": "sdpa",
    "offline": True,
    "non_streaming_mode": True,
    "cudnn_enabled": True,
}
FASTER = {"non_streaming_mode": True, "max_new_tokens": 2048, "min_new_tokens": 2, **TALKER}
AUDIO16K = np.linspace(-0.5, 0.5, 16_000, dtype="<f4")


@pytest.fixture
def libs(monkeypatch: pytest.MonkeyPatch):
    libraries = install(monkeypatch)
    monkeypatch.setattr(engines, "metadata", SimpleNamespace(version=lambda name: f"{len(name)}.0"))
    return libraries


def load(engine: engines.Engine, role: str, loop: str | None = "faster") -> dict:
    loop = loop if role in ("design", "base") else None
    return engine.load(role=role, model_id="Qwen/Qwen3-TTS", revision="a" * 40, snapshot=SNAPSHOT, loop=loop)


def opened(libs, role: str, loop: str = "faster") -> engines.Engine:
    engine = engines.open_engine()
    load(engine, role, loop)
    libs.calls.clear()
    return engine


def checked(facts: dict) -> dict:
    """The facts, as the worker checks them before it replies."""
    protocol.check_reply({"op": "load", "id": 1}, {"id": 1, "ok": True, "seconds": 0.0, "facts": facts})
    return facts


def design(engine: engines.Engine, text: str = "Good morning to you.") -> tuple[bytes, int, dict]:
    return engine.design(text=text, instruct="Warm.", language="English")


def test_opening_needs_a_cuda_gpu_and_names_the_engines_locked_packages_cuda_and_device(libs):
    libs.cuda = False
    with pytest.raises(RuntimeError, match="sees no CUDA GPU"):
        engines.open_engine()
    libs.cuda = True
    identity = engines.open_engine().identity()
    packages = {name: f"{len(name)}.0" for name in engines.PACKAGES}
    assert identity == {"packages": packages, "cuda": "13.2", "device": "NVIDIA GB10 #0"}
    assert {"torch", "nvidia-cudnn-cu13", "transformers", "qwen-tts-hf", "faster-qwen3-tts"} <= set(packages)
    assert all(canonical(name) in shipped_lock().pins for name in packages)  # Each is in the environment.
    ready = {"event": "ready", "grant": GRANT, "executable": "/engine/bin/python", "source_sha256": "0" * 64}
    protocol.check_open_answer({**ready, **identity}, GRANT)
    assert libs.calls == []  # Opening loads nothing.


@pytest.mark.parametrize("role", ["design", "base"])
def test_a_speech_role_loads_on_the_cpu_is_cloned_then_moved_then_captured_and_warmed(libs, role):
    engine = engines.open_engine()
    facts = load(engine, role)
    tiny = "faster.design" if role == "design" else "faster.clone"
    prompt = ["create_voice_clone_prompt"] if role == "base" else []
    assert libs.names() == [
        "qwen_tts.from_pretrained", *["clone"] * 4, "to", "to", "synchronize",
        "PredictorGraph", "TalkerGraph", "FasterQwen3TTS", "warmup", "capture",
        *prompt, tiny, "prefill_kv", "synchronize",
    ]  # fmt: skip
    assert libs.args("qwen_tts.from_pretrained") == [{"path": SNAPSHOT, **ON_THE_CPU}]
    cloned = [(call["tensor"], call["already"]) for call in libs.args("clone")]
    assert cloned == [
        ("tts.weight", False),
        ("tts.inv_freq", False),
        ("codec.weight", False),
        ("codec.inv_freq", False),
    ]
    assert libs.args("to") == [{"module": name, "device": "cuda:0", "cloned": True} for name in ("tts", "codec")]
    speech = engine.speech[role]
    assert speech.wrapper.device == speech.wrapper.model.speech_tokenizer.device == "device:cuda:0"
    [predictor] = libs.args("PredictorGraph")
    assert predictor.pop("arguments")[1:] == ("predictor-config", 2048)
    assert predictor == {"device": "cuda:0", "dtype": BF16, **SUBTALKER}
    [talker] = libs.args("TalkerGraph")
    assert (talker["model"], talker["device"], talker["dtype"], talker["max_seq_len"]) == (
        "talker-backbone", "cuda:0", BF16, 1024
    )  # fmt: skip
    [faster] = libs.args("FasterQwen3TTS")
    assert faster.pop("base") is speech.wrapper
    assert faster == {"talker": 1024, "device": "cuda:0", "dtype": BF16, "max_seq_len": 1024}
    assert libs.args("capture") == [{"max_seq_len": 1024, "prefill_len": 100, "num_warmup": 3}]
    [warm] = libs.args(tiny)
    tiny_call = {**FASTER, "text": "Hi.", "language": "English", "max_new_tokens": 32}
    if role == "design":
        assert warm == {**tiny_call, "instruct": "A calm adult voice."}
    else:
        [made] = libs.args("create_voice_clone_prompt")
        reference, rate = made.pop("ref_audio")
        assert rate == 24_000 and reference.size == 24_000 and 0.09 < np.abs(reference).max() <= 0.1  # A tone.
        assert made == {"ref_text": "Hi."}
        assert warm == {**tiny_call, "voice_clone_prompt": ["prompt"], "xvec_only": False, "append_silence": True}
    assert checked(facts).keys() >= {"read_seconds", "move_seconds", "warm_seconds"}
    expected = {**CONTROLS, "loop": "faster", "max_seq_len": 1024, "gpu_allocated_bytes": 4_200_000_000}
    assert {key: facts[key] for key in expected} == expected


def test_the_stock_loop_is_one_switch_in_the_same_environment(libs):
    facts = load(engines.open_engine(), "design", "stock")
    assert libs.names() == [
        "qwen_tts.from_pretrained", *["clone"] * 4, "to", "to", "synchronize", "stock.design", "synchronize"
    ]  # fmt: skip
    [warm] = libs.args("stock.design")
    assert warm == {
        "text": "Hi.", "language": "English", "instruct": "A calm adult voice.", "non_streaming_mode": True,
        "max_new_tokens": 32, **TALKER, **STOCK_SUBTALKER,
    }  # fmt: skip
    assert (facts["loop"], facts["max_seq_len"]) == ("stock", None)


@pytest.mark.parametrize("role", ["asr", "align"])
def test_recognition_and_alignment_load_the_same_way_and_warm_with_one_tiny_call(libs, role):
    engine = engines.open_engine()
    facts = load(engine, role)
    tiny = ["apply_transcription_request", "inputs.to", "asr.generate"]
    if role == "align":
        tiny = ["prepare_forced_aligner_inputs", "inputs.to", "align.forward", "decode_forced_alignment"]
    assert libs.names() == [
        f"{role}.from_pretrained", "processor.from_pretrained", "clone", "clone", "to", "synchronize", *tiny,
        "synchronize",
    ]  # fmt: skip
    assert libs.args(f"{role}.from_pretrained") == [{"path": SNAPSHOT, **ON_THE_CPU}]
    assert libs.args("processor.from_pretrained") == [{"path": SNAPSHOT, "local_files_only": True}]
    assert libs.args("to") == [{"module": role, "device": "cuda:0", "cloned": True}]
    if role == "asr":
        assert libs.args("asr.generate")[0]["max_new_tokens"] == 8
    assert (facts["loop"], facts["max_seq_len"]) == (None, None) and checked(facts)


def test_a_design_call_sends_exact_settings_and_returns_float32_samples_with_their_facts(libs):
    engine = opened(libs, "design")
    samples, rate, facts = design(engine)
    expected = {**FASTER, "text": "Good morning to you.", "instruct": "Warm.", "language": "English"}
    assert libs.args("faster.design") == [expected]
    audio = np.frombuffer(samples, dtype="<f4")
    assert rate == 24_000 and audio.size == 12 * UPSAMPLE
    assert np.array_equal(audio, (0.5 * np.sin(np.arange(12 * UPSAMPLE) / 10)).astype(np.float32))
    peak = facts.pop("peak")
    assert peak == pytest.approx(0.5, abs=1e-3)
    assert checked(facts) == {
        "loop": "faster", **CONTROLS, **TALKER, "seed": None, **{f"subtalker_{k}": v for k, v in SUBTALKER.items()},
        "append_silence": None, "max_seq_len": 1024, "min_new_tokens": 2, "max_new_tokens": 2048,
        "text_tokens": 4, "prefill_tokens": 20, "frames": 12,
    }  # fmt: skip


def test_a_clone_call_decodes_verified_bytes_and_pads_with_half_a_second_of_silence_in_either_loop(libs):
    ref = b"RIFF-verified-reference-wav"
    base_fast = opened(libs, "base")
    _, _, faster = base_fast.clone(text="Say it.", language="Italian", ref=ref, ref_text="Words.")
    assert libs.args("soundfile.read") == [{"data": ref, "dtype": "float32", "always_2d": False}]
    [made] = libs.args("create_voice_clone_prompt")
    padded, rate = made.pop("ref_audio")
    assert rate == 24_000 and padded.size == 48_000 + 12_000
    assert np.all(padded[:48_000] == np.float32(0.1)) and not padded[48_000:].any()
    assert made == {"ref_text": "Words.", "x_vector_only_mode": False}
    expected = {**FASTER, "text": "Say it.", "language": "Italian", "voice_clone_prompt": ["prompt"]}
    assert libs.args("faster.clone") == [{**expected, "xvec_only": False, "append_silence": True}]
    assert (faster["loop"], faster["append_silence"]) == ("faster", True)
    # Repeat with identical verified bytes reuses the content-addressed prompt cache without re-decoding.
    libs.calls.clear()
    base_fast.clone(text="Again.", language="Italian", ref=ref, ref_text="Words.")
    assert libs.args("soundfile.read") == [] and libs.args("create_voice_clone_prompt") == []

    _, _, stock = opened(libs, "base", "stock").clone(text="Say it.", language="Italian", ref=ref, ref_text="Words.")
    assert libs.args("soundfile.read") == [{"data": ref, "dtype": "float32", "always_2d": False}]
    [call] = libs.args("stock.clone")
    assert call == {
        "text": "Say it.", "language": "Italian", "voice_clone_prompt": ["prompt"], "x_vector_only_mode": False,
        "non_streaming_mode": True, "max_new_tokens": 2048, **TALKER, **STOCK_SUBTALKER,
    }  # fmt: skip
    assert (stock["loop"], stock["append_silence"], stock["max_seq_len"], stock["prefill_tokens"]) == (
        "stock", True, None, None
    )  # fmt: skip


def test_a_line_whose_prompt_leaves_room_gets_the_short_cache_and_a_longer_one_the_long_cache(libs):
    engine = opened(libs, "design")
    libs.tokens = {"fits": 100, "just over": 100, "long": 160}  # Room: six frames a token.
    libs.lines = {"fits": Line(423, 300), "just over": Line(424, 300), "long": Line(100, 500)}
    assert design(engine, "fits")[2]["max_seq_len"] == 1024  # 423 + 600 = 1023 positions: the last one.
    assert libs.names() == ["faster.design", "prefill_kv"]
    libs.calls.clear()
    _, _, over = design(engine, "just over")  # Turned away before decoding; the long cache is built for it.
    assert libs.names() == ["faster.design", "TalkerGraph", "capture", "faster.design", "prefill_kv"]
    assert libs.args("TalkerGraph")[0]["max_seq_len"] == libs.args("prefill_kv")[0]["max_seq_len"] == 2048
    assert libs.args("capture") == [{"max_seq_len": 2048, "prefill_len": 100, "num_warmup": 3}]
    assert (over["max_seq_len"], over["prefill_tokens"], over["frames"]) == (2048, 424, 300)
    libs.calls.clear()
    assert design(engine, "long")[2]["max_seq_len"] == 2048
    assert libs.names() == ["faster.design", "faster.design", "prefill_kv"]  # Built once.
    libs.calls.clear()
    design(engine, "fits")
    assert libs.args("prefill_kv") == [{"max_seq_len": 1024, "length": 423}]  # The short cache is back.


def test_a_line_the_short_cache_cuts_off_after_all_is_generated_again_with_the_long_one(libs):
    engine = opened(libs, "design")
    libs.tokens, libs.lines = {"slow": 10}, {"slow": Line(50, 1500)}  # Far more frames than its text suggests.
    _, _, facts = design(engine, "slow")
    assert [call["max_seq_len"] for call in libs.args("prefill_kv")] == [1024, 2048]
    assert (facts["max_seq_len"], facts["frames"]) == (2048, 1500)


@pytest.mark.parametrize(
    ("take", "line", "code", "words"),
    [
        ("one_sample", Line(), "output_refused", "produced no speech"),
        ("silent", Line(), "output_refused", "only silence"),
        ("nan", Line(), "output_refused", "samples that are not numbers"),
        ("over_range", Line(), "output_refused", "out-of-range audio"),
        ("stereo", Line(), "output_refused", "non-mono audio"),
        ("speech", Line(50, 5000), "output_refused", "too long for one take"),  # Cut at the long cache's end.
        ("speech", Line(2047, 5), "input_refused", "too long for the speech engine to start"),
    ],
)
def test_speech_that_cannot_be_used_is_refused_in_words_and_the_worker_keeps_serving(libs, take, line, code, words):
    engine = opened(libs, "design")
    libs.take, libs.lines = take, {"Good morning to you.": line}
    with pytest.raises(engines.Refused, match=words) as refused:
        design(engine)
    assert protocol.engine_code(refused.value) == code and code in protocol.ENGINE_REFUSALS


def test_the_stock_loop_refuses_a_line_cut_at_its_frame_cap_and_keeps_one_ended_just_before(libs):
    engine = opened(libs, "design", "stock")
    libs.lines = {"Good morning to you.": Line(20, 2046)}
    assert design(engine)[2]["frames"] == 2046
    for capped in (2047, 5000):  # Prefill emits no codec frame, so hitting 2048 steps yields 2047 frames.
        libs.lines = {"Good morning to you.": Line(20, capped)}
        with pytest.raises(engines.Refused, match="stopped after 164 s of speech") as refused:
            design(engine)
        assert protocol.engine_code(refused.value) == "output_refused"


def test_recognition_hears_the_audio_alone_within_its_cap_and_refuses_a_transcript_cut_at_it(libs):
    engine = opened(libs, "asr")
    transcript, facts = engine.recognize(audio=AUDIO16K.tobytes(), language="English")
    assert transcript == "Hello there."
    [asked] = libs.args("apply_transcription_request")
    assert np.array_equal(asked.pop("audio"), AUDIO16K) and asked == {"language": "English", "sampling_rate": 16_000}
    assert libs.args("inputs.to") == [{"arguments": ("cuda:0", BF16)}]
    [generated] = libs.args("asr.generate")
    assert (generated["max_new_tokens"], generated["inference"]) == (1024, True)
    assert libs.args("decode") == [{"tokens": [1, 2, 3, EOS], "return_format": "parsed"}]  # Only the new tokens.
    assert checked(facts) == {**CONTROLS, "do_sample": False, "max_new_tokens": 1024, "new_tokens": 4}
    libs.asr_tokens = 1024  # Ended by the model on the last token the cap allows.
    assert engine.recognize(audio=AUDIO16K.tobytes(), language="English")[1]["new_tokens"] == 1024
    libs.asr_ended = False
    with pytest.raises(engines.Refused, match="limit of 1024 tokens") as refused:
        engine.recognize(audio=AUDIO16K.tobytes(), language="English")
    assert protocol.engine_code(refused.value) == "output_refused"


def test_alignment_places_the_supplied_words_and_refuses_times_that_are_not_numbers(libs):
    engine = opened(libs, "align")
    words, facts = engine.align(audio=AUDIO16K.tobytes(), text="hello", language="English")
    assert words == [("hello", 0.0, 0.4)] and checked(facts) == {**CONTROLS, "words": 1}
    [prepared] = libs.args("prepare_forced_aligner_inputs")
    assert np.array_equal(prepared.pop("audio"), AUDIO16K)
    assert prepared == {"transcript": "hello", "language": "English", "sampling_rate": 16_000}
    assert libs.args("align.forward")[0]["inference"] is True
    assert libs.args("decode_forced_alignment") == [
        {"logits": "logits", "input_ids": "aligner-ids", "word_lists": [["hello"]], "timestamp_token_id": TIMESTAMP}
    ]
    libs.words = [{"text": "hello", "start_time": float("nan"), "end_time": 0.4}]
    with pytest.raises(engines.Refused, match="not numbers") as refused:
        engine.align(audio=AUDIO16K.tobytes(), text="hello", language="English")
    assert protocol.engine_code(refused.value) == "output_refused"


@pytest.mark.parametrize(("language", "splitter"), [("Japanese", "nagisa"), ("Korean", "soynlp")])
def test_japanese_and_korean_alignment_are_refused_before_the_aligner_is_touched(libs, language, splitter):
    engine = engines.open_engine()  # No aligner loaded, and none asked for.
    with pytest.raises(engines.Refused, match=splitter) as refused:
        engine.align(audio=AUDIO16K.tobytes(), text="a", language=language)
    assert protocol.engine_code(refused.value) == "unsupported" and libs.calls == []


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (OutOfMemoryError("CUDA out of memory."), "cuda_fatal"),
        (AcceleratorError("an illegal memory access was encountered"), "cuda_fatal"),
        (RuntimeError("CUDA error: device-side assert triggered"), "cuda_fatal"),
        (RuntimeError("CUBLAS_STATUS_EXECUTION_FAILED when calling cublasGemmEx"), "cuda_fatal"),
        (RuntimeError("CUDNN_STATUS_INTERNAL_ERROR"), "cuda_fatal"),
        (ValueError("CUDA option is invalid for this voice"), None),
        (RuntimeError("Please check the CUDA documentation"), None),
        (ValueError("Loaded model does not support voice design generation"), None),
    ],
)
def test_a_gpu_failure_ends_the_worker_and_any_other_failure_stays_what_it_is(libs, failure, code):
    engine = opened(libs, "design")
    libs.fail = failure
    with pytest.raises(Exception) as raised:
        design(engine)
    assert protocol.engine_code(raised.value) == code
    assert raised.value is failure if code is None else raised.value.__cause__ is failure
    libs.fail = OutOfMemoryError("CUDA out of memory.")  # While loading too: the warm-up call.
    with pytest.raises(engines.Refused) as loading:
        load(engines.open_engine(), "base")
    assert protocol.engine_code(loading.value) == "cuda_fatal"
