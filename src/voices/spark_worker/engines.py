"""The DGX Spark worker's speech engine on ``cuda:0``, run by ``main.py`` only after ``open``.

Imports only the standard library at module load; Torch, NumPy and model libraries load inside ``open_engine``.
"""

import hashlib
import importlib.metadata as metadata
import io
import math
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from typing import Any

DEVICE = "cuda:0"
SHORT, LONG = 1024, 2048  # Faster talker cache sizes (prompt + frames).
FRAMES_PER_TOKEN = 6
MAX_NEW_TOKENS = 2048  # Max generated frames (~164 s at 12.5 Hz).
ASR_MAX_NEW_TOKENS = 1024
SILENT_PEAK = 1e-3  # -60 dBFS floor.
MAX_PEAK = 1.0
MAX_PROMPTS = 8  # Bounded content-addressed clone-prompt cache.
RATE_16K = 16_000
_GPU_FAILURE = re.compile(
    r"(?:CUDA error:|CUBLAS_STATUS_[A-Z0-9_]+|CUDNN_STATUS_[A-Z0-9_]+|CUSOLVER_STATUS_[A-Z0-9_]+|"
    r"CURAND_STATUS_[A-Z0-9_]+|NCCL error|cudaError[A-Z][A-Za-z0-9_]*|"
    r"CUDA out of memory|device-side assert|an illegal memory access)",
    re.IGNORECASE,
)
SAMPLING: dict[str, Any] = {
    "do_sample": True,
    "temperature": 0.9,
    "top_k": 50,
    "top_p": 1.0,
    "repetition_penalty": 1.05,
}
SUBTALKER: dict[str, Any] = {"do_sample": True, "temperature": 0.9, "top_k": 50, "top_p": 1.0}
CONTROLS: dict[str, Any] = {"dtype": "bfloat16", "attention": "sdpa", "offline": True, "non_streaming_mode": True}
PACKAGES = (
    "torch nvidia-cudnn-cu13 transformers accelerate tokenizers safetensors huggingface-hub qwen-tts-hf "
    "faster-qwen3-tts numpy soundfile librosa"
).split()
UNALIGNABLE = {"Japanese": "nagisa", "Korean": "soynlp"}
TINY_TEXT, TINY_INSTRUCT, TINY_FRAMES = "Hi.", "A calm adult voice.", 32


class Refused(Exception):
    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


class _NoRoom(Exception):
    pass


def open_engine() -> "Engine":
    torch = import_module("torch")
    if not torch.cuda.is_available():
        raise RuntimeError("Torch in the speech engine's environment sees no CUDA GPU.")
    return Engine(torch, import_module("numpy"))


class Engine:
    def __init__(self, torch: Any, np: Any) -> None:
        self.torch, self.np = torch, np
        self.speech: dict[str, Speech] = {}
        self.heard: dict[str, Heard] = {}
        known = (
            getattr(torch.cuda, "OutOfMemoryError", None),
            getattr(torch, "AcceleratorError", None),
            getattr(torch.cuda, "CudaError", None),
            getattr(torch.cuda, "DeferredCudaCallError", None),
        )
        self._gpu_errors = tuple(kind for kind in known if isinstance(kind, type))

    def identity(self) -> dict[str, object]:
        return {
            "packages": {name: metadata.version(name) for name in PACKAGES},
            "cuda": self.torch.version.cuda,
            "device": self.torch.cuda.get_device_name(0),
        }

    def facts(self) -> dict[str, Any]:
        return {**CONTROLS, "cudnn_enabled": bool(self.torch.backends.cudnn.enabled)}

    def load(self, *, role: str, model_id: str, revision: str, snapshot: str, loop: str | None) -> dict[str, Any]:
        torch, started = self.torch, time.monotonic()
        options = dict(device_map="cpu", dtype=torch.bfloat16, attn_implementation="sdpa", local_files_only=True)
        with self._gpu():
            if role in ("design", "base"):
                wrapper = import_module("qwen_tts").Qwen3TTSModel.from_pretrained(snapshot, **options)
                read, moved = self._to_gpu(wrapper.model, wrapper.model.speech_tokenizer.model)
                wrapper.device = wrapper.model.speech_tokenizer.device = torch.device(DEVICE)
                self.speech[role] = Speech(self, role, wrapper, loop == "faster")
                self.speech[role].warm()
            else:
                transformers = import_module("transformers")
                kind = "Qwen3ASRForConditionalGeneration" if role == "asr" else "AutoModelForTokenClassification"
                model = getattr(transformers, kind).from_pretrained(snapshot, **options)
                processor = transformers.AutoProcessor.from_pretrained(snapshot, local_files_only=True)
                read, moved = self._to_gpu(model)
                self.heard[role] = Heard(self, role, model, processor)
                self.heard[role].warm()
            torch.cuda.synchronize()
            warmed = time.monotonic()
        facts: dict[str, Any] = {"loop": loop, **self.facts(), "max_seq_len": SHORT if loop == "faster" else None}
        facts |= {"read_seconds": read - started, "move_seconds": moved - read, "warm_seconds": warmed - moved}
        return {**facts, "gpu_allocated_bytes": int(torch.cuda.memory_allocated())}

    def _to_gpu(self, *modules: Any) -> tuple[float, float]:
        started = time.monotonic()
        for module in modules:
            for tensor in (*module.parameters(), *module.buffers()):
                tensor.data = tensor.data.clone()
        for module in modules:
            module.to(DEVICE)
        self.torch.cuda.synchronize()
        return started, time.monotonic()

    def design(self, *, text: str, instruct: str, language: str) -> tuple[bytes, int, dict[str, Any]]:
        with self._gpu():
            return self.speech["design"].speak(text, language, {"instruct": instruct})

    def clone(self, *, text: str, language: str, ref: bytes, ref_text: str) -> tuple[bytes, int, dict[str, Any]]:
        with self._gpu():
            return self.speech["base"].clone(text, language, ref, ref_text)

    def recognize(self, *, audio: bytes, language: str) -> tuple[str, dict[str, Any]]:
        with self._gpu():
            return self.heard["asr"].recognize(self.np.frombuffer(audio, dtype="<f4"), language)

    def align(self, *, audio: bytes, text: str, language: str) -> tuple[list[tuple[str, float, float]], dict[str, Any]]:
        if language in UNALIGNABLE:
            raise Refused(
                "unsupported",
                f"Word alignment in {language} needs the {UNALIGNABLE[language]} word splitter, which the DGX "
                "Spark's speech engine does not include.",
            )
        with self._gpu():
            return self.heard["align"].align(self.np.frombuffer(audio, dtype="<f4"), text, language)

    @contextmanager
    def _gpu(self) -> Iterator[None]:
        try:
            yield
        except Refused:
            raise
        except Exception as error:
            if isinstance(error, self._gpu_errors) or (
                isinstance(error, RuntimeError) and _GPU_FAILURE.search(str(error)) is not None
            ):
                raise Refused("cuda_fatal", f"The GPU failed during this call: {error}") from error
            raise

    def tone(self, rate: int, seconds: float) -> Any:
        np = self.np
        return (0.1 * np.sin(2 * np.pi * 220 * np.arange(int(rate * seconds)) / rate)).astype(np.float32)


class Speech:
    def __init__(self, engine: Engine, role: str, wrapper: Any, faster: bool) -> None:
        self.engine, self.role, self.wrapper = engine, role, wrapper
        self.upsample = int(wrapper.model.speech_tokenizer.get_decode_upsample_rate())
        self.talkers: dict[int, Talker] = {}
        self._prompts: dict[tuple[bytes, bytes], Any] = {}
        self.fast: Any = None
        if faster:
            bf16, code = engine.torch.bfloat16, wrapper.model.talker.code_predictor
            graph = import_module("faster_qwen3_tts.predictor_graph").PredictorGraph
            hidden = wrapper.model.config.talker_config.hidden_size
            predictor = graph(code, code.model.config, hidden, device=DEVICE, dtype=bf16, **SUBTALKER)
            self.fast = import_module("faster_qwen3_tts").FasterQwen3TTS(
                wrapper, predictor, self.talker(SHORT), device=DEVICE, dtype=bf16, max_seq_len=SHORT
            )
            self.fast.warmup()

    def talker(self, limit: int) -> "Talker":
        if limit not in self.talkers:
            model, torch = self.wrapper.model, self.engine.torch
            graph = import_module("faster_qwen3_tts.talker_graph").TalkerGraph(
                model.talker.model, model.config.talker_config, device=DEVICE, dtype=torch.bfloat16, max_seq_len=limit
            )
            if self.fast is not None:
                graph.capture(prefill_len=100, num_warmup=3)
            self.talkers[limit] = Talker(graph)
        return self.talkers[limit]

    def warm(self) -> None:
        if self.role == "design":
            voice: dict[str, Any] = {"instruct": TINY_INSTRUCT}
        else:
            reference = (self.engine.tone(24_000, 1.0), 24_000)
            voice = {"voice_clone_prompt": self.wrapper.create_voice_clone_prompt(ref_audio=reference, ref_text="Hi.")}
        self.once(TINY_TEXT, "English", TINY_FRAMES, voice)

    def clone(self, text: str, language: str, ref: bytes, ref_text: str) -> tuple[bytes, int, dict[str, Any]]:
        """Synthesize using only the verified ``ref`` bytes (never re-reading a path)."""
        key = (hashlib.sha256(ref).digest(), hashlib.sha256(ref_text.encode("utf-8")).digest())
        prompt = self._prompts.get(key)
        if prompt is None:
            padded = self._padded(ref)
            prompt = self.wrapper.create_voice_clone_prompt(
                ref_audio=padded, ref_text=ref_text, x_vector_only_mode=False
            )
            if len(self._prompts) >= MAX_PROMPTS:
                self._prompts.pop(next(iter(self._prompts)))
            self._prompts[key] = prompt
        return self.speak(text, language, {"voice_clone_prompt": prompt})

    def speak(self, text: str, language: str, voice: dict[str, Any]) -> tuple[bytes, int, dict[str, Any]]:
        np = self.engine.np
        tokens = len(self.wrapper.processor.tokenizer(text)["input_ids"])
        if self.fast is None:
            audio, rate = self.once(text, language, MAX_NEW_TOKENS, voice)
            limit = prefill = None
            frames = round(audio.size / self.upsample)
            # In qwen-tts-hf prefill emits no codec frame, so hitting MAX_NEW_TOKENS yields MAX_NEW_TOKENS - 1 frames.
            cut = frames >= MAX_NEW_TOKENS - 1
        else:
            audio, rate, limit, prefill = self._fitted(text, language, voice, tokens)
            frames = round(audio.size / self.upsample)
            cut = prefill + frames >= limit or frames >= MAX_NEW_TOKENS
        if audio.size <= 1:
            raise Refused("output_refused", "The speech engine produced no speech for this line.")
        if not np.isfinite(audio).all():
            raise Refused("output_refused", "The speech engine produced audio with samples that are not numbers.")
        if cut:
            raise Refused(
                "output_refused",
                f"This line is too long for one take: the speech engine stopped after {audio.size / rate:.0f} s of "
                "speech, before the line ended. Split it into shorter lines.",
            )
        peak = float(np.max(np.abs(audio)))
        if peak < SILENT_PEAK:
            raise Refused("output_refused", "The speech engine produced only silence for this line.")
        if peak > MAX_PEAK:
            raise Refused(
                "output_refused", f"The speech engine produced out-of-range audio (peak {peak:.3f} exceeds 1.0)."
            )
        loop = "stock" if self.fast is None else "faster"
        facts: dict[str, Any] = {"loop": loop, **self.engine.facts(), **SAMPLING, "seed": None}
        facts |= {f"subtalker_{key}": value for key, value in SUBTALKER.items()}
        facts |= {"append_silence": self.role == "base" or None, "max_seq_len": limit, "min_new_tokens": 2}
        facts |= {"max_new_tokens": MAX_NEW_TOKENS, "text_tokens": tokens, "prefill_tokens": prefill, "frames": frames}
        facts["peak"] = peak
        return audio.astype("<f4").tobytes(), rate, facts

    def _fitted(self, text: str, language: str, voice: dict[str, Any], tokens: int) -> tuple[Any, int, int, int]:
        short = self.talker(SHORT)
        short.room = tokens * FRAMES_PER_TOKEN
        self.fast.talker_graph = short
        try:
            audio, rate = self.once(text, language, MAX_NEW_TOKENS, voice)
            if short.prefill + round(audio.size / self.upsample) < SHORT:
                return audio, rate, SHORT, short.prefill
        except _NoRoom:
            pass
        long = self.talker(LONG)
        long.room = 1
        self.fast.talker_graph = long
        try:
            audio, rate = self.once(text, language, MAX_NEW_TOKENS, voice)
        except _NoRoom as error:
            raise Refused(
                "input_refused", "This line is too long for the speech engine to start. Split it into shorter lines."
            ) from error
        finally:
            self.fast.talker_graph = short
        return audio, rate, LONG, long.prefill

    def once(self, text: str, language: str, cap: int, voice: dict[str, Any]) -> tuple[Any, int]:
        call: dict[str, Any] = {"text": text, "language": language, "max_new_tokens": cap, **SAMPLING}
        call["non_streaming_mode"] = True
        if self.fast is not None:
            call["min_new_tokens"] = 2
            if self.role == "design":
                wavs, rate = self.fast.generate_voice_design(**call, **voice)
            else:
                wavs, rate = self.fast.generate_voice_clone(**call, **voice, xvec_only=False, append_silence=True)
        else:
            call |= {f"subtalker_{'dosample' if key == 'do_sample' else key}": v for key, v in SUBTALKER.items()}
            if self.role == "design":
                wavs, rate = self.wrapper.generate_voice_design(**call, **voice)
            else:
                wavs, rate = self.wrapper.generate_voice_clone(**call, **voice, x_vector_only_mode=False)
        if len(wavs) != 1:
            raise RuntimeError(f"the speech model returned {len(wavs)} takes for one line")
        raw = self.engine.np.asarray(wavs[0], dtype=self.engine.np.float32)
        if raw.ndim == 1:
            audio = raw
        elif raw.ndim == 2 and 1 in raw.shape:
            audio = raw.reshape(-1)
        else:
            raise Refused("output_refused", f"The speech engine produced non-mono audio with shape {tuple(raw.shape)}.")
        return audio, int(rate)

    def _padded(self, ref: bytes) -> tuple[Any, int]:
        np = self.engine.np
        audio, rate = import_module("soundfile").read(io.BytesIO(ref), dtype="float32", always_2d=False)
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        return np.concatenate([audio, np.zeros(int(0.5 * rate), dtype=np.float32)]), int(rate)


class Talker:
    def __init__(self, graph: Any) -> None:
        self.graph, self.room, self.prefill = graph, 0, 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.graph, name)

    def prefill_kv(self, past_key_values: Any) -> int:
        if int(past_key_values.get_seq_length()) + self.room > self.graph.max_seq_len - 1:
            raise _NoRoom()
        self.prefill = int(self.graph.prefill_kv(past_key_values))
        return self.prefill


class Heard:
    def __init__(self, engine: Engine, role: str, model: Any, processor: Any) -> None:
        self.engine, self.role, self.model, self.processor = engine, role, model, processor

    def warm(self) -> None:
        tone = self.engine.tone(RATE_16K, 0.5)
        if self.role == "asr":
            self._generate(tone, "English", 8)
        else:
            self.align(tone, TINY_TEXT, "English")

    def recognize(self, audio: Any, language: str) -> tuple[str, dict[str, Any]]:
        continuation, ended = self._generate(audio, language, ASR_MAX_NEW_TOKENS)
        tokens = int(continuation.shape[1])
        if tokens >= ASR_MAX_NEW_TOKENS and not ended:
            raise Refused(
                "output_refused",
                f"Speech recognition reached its limit of {ASR_MAX_NEW_TOKENS} tokens before the end of the "
                "recording, so its transcript would be cut off. Transcribe a shorter recording.",
            )
        transcript = self.processor.decode(continuation[0], return_format="parsed")["transcription"]
        facts: dict[str, Any] = {**self.engine.facts(), "do_sample": bool(self.model.generation_config.do_sample)}
        return transcript, {**facts, "max_new_tokens": ASR_MAX_NEW_TOKENS, "new_tokens": tokens}

    def _generate(self, audio: Any, language: str, cap: int) -> tuple[Any, bool]:
        torch = self.engine.torch
        request = self.processor.apply_transcription_request(audio=audio, language=language, sampling_rate=RATE_16K)
        inputs = request.to(DEVICE, torch.bfloat16)
        with torch.inference_mode():
            generated = self.model.generate(**inputs, max_new_tokens=cap)
        continuation = generated[:, inputs["input_ids"].shape[1] :]
        eos = self.model.generation_config.eos_token_id
        ended = continuation.shape[1] > 0 and int(continuation[0, -1]) in (eos if isinstance(eos, list) else [eos])
        return continuation, bool(ended)

    def align(self, audio: Any, text: str, language: str) -> tuple[list[tuple[str, float, float]], dict[str, Any]]:
        torch = self.engine.torch
        inputs, word_lists = self.processor.prepare_forced_aligner_inputs(
            audio=audio, transcript=text, language=language, sampling_rate=RATE_16K
        )
        inputs = inputs.to(DEVICE, torch.bfloat16)
        with torch.inference_mode():
            output = self.model(**inputs)
        found = self.processor.decode_forced_alignment(
            logits=output.logits,
            input_ids=inputs["input_ids"],
            word_lists=word_lists,
            timestamp_token_id=self.model.config.timestamp_token_id,
        )[0]
        words = [(str(word["text"]), float(word["start_time"]), float(word["end_time"])) for word in found]
        if not all(math.isfinite(start) and math.isfinite(end) for _, start, end in words):
            raise Refused("output_refused", "Word alignment produced times that are not numbers.")
        return words, {**self.engine.facts(), "words": len(words)}
