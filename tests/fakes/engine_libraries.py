"""Stand-ins for what the DGX Spark worker's engine imports: Torch, qwen-tts, faster-qwen3-tts, Transformers and
soundfile, as plain modules that record every call, its exact arguments and its order in ``Libraries.calls``.

``install(monkeypatch)`` puts them in ``sys.modules`` (NumPy stays real) and returns the ``Libraries`` a test scripts.
They copy only what the engine relies on, as read in the locked wheels (faster-qwen3-tts 0.5.4, qwen-tts-hf
0.1.1.post1, Transformers 5.15.1): the faster loop reads its prompt into the talker cache with ``prefill_kv`` and stops
at the cache's end, so a line cut there has exactly ``max_seq_len - prompt`` frames; the stock loop stops at
``max_new_tokens``; a frame decodes to 1920 samples at 24 kHz. They show how the engine drives those libraries, not
how the libraries behave: only a run on the Spark shows that.
"""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
import pytest

BF16 = "torch.bfloat16"
RATE = 24_000
UPSAMPLE = 1920
EOS = 151_645
TIMESTAMP = 151_705


class OutOfMemoryError(RuntimeError):
    """Torch's ``torch.cuda.OutOfMemoryError``."""


class AcceleratorError(RuntimeError):
    """Torch's ``torch.AcceleratorError``, raised for CUDA failures."""


@dataclass
class Line:
    """How the speech models treat one line: its prompt's length in the talker cache and its frames up to EOS."""

    prompt: int = 20
    frames: int = 12


@dataclass
class Libraries:
    """What the stand-ins answer, and every call they saw."""

    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    cuda: bool = True
    lines: dict[str, Line] = field(default_factory=dict)  # By text; any other line gets Line().
    tokens: dict[str, int] = field(default_factory=dict)  # Text tokens by text; otherwise one per word.
    take: str = "speech"  # Or "one_sample", "silent", "nan".
    fail: BaseException | None = None  # Raised by the next generation.
    asr_tokens: int = 4
    asr_ended: bool = True
    words: list[dict[str, Any]] = field(default_factory=lambda: [{"text": "hello", "start_time": 0.0, "end_time": 0.4}])
    inference: bool = False

    def log(self, name: str, **arguments: Any) -> None:
        self.calls.append((name, arguments))

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def args(self, name: str) -> list[dict[str, Any]]:
        return [arguments for called, arguments in self.calls if called == name]

    def speech(self, text: str, cap: int, graph: Any = None) -> tuple[list[np.ndarray], int]:
        if self.fail is not None:
            failure, self.fail = self.fail, None
            raise failure
        line = self.lines.get(text, Line())
        frames = min(line.frames, cap)
        if graph is not None:
            graph.prefill_kv(Past(line.prompt))
            frames = min(frames, graph.max_seq_len - line.prompt)  # The loop breaks at the cache's last position.
        audio = (0.5 * np.sin(np.arange(frames * UPSAMPLE) / 10)).astype(np.float32)
        if self.take == "one_sample":
            audio = np.zeros(1, np.float32)
        elif self.take == "silent":
            audio[:] = 0.0
        elif self.take == "nan":
            audio[3] = np.nan
        elif self.take == "over_range":
            audio[3] = 1.25
        elif self.take == "stereo":
            audio = np.stack([audio, audio], axis=1)
        return [audio], RATE


_current = Libraries()


class Tensor:
    def __init__(self, owner: str, name: str, cloned: bool = False) -> None:
        self.owner, self.name, self.cloned = owner, name, cloned
        self.data = self

    def clone(self) -> "Tensor":
        _current.log("clone", tensor=f"{self.owner}.{self.name}", already=self.cloned)
        return Tensor(self.owner, self.name, cloned=True)


class Module:
    """A model with one parameter and one buffer, which notes whether both were cloned when it moves."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._tensors = [Tensor(name, "weight"), Tensor(name, "inv_freq")]

    def parameters(self) -> Iterator[Tensor]:
        return iter(self._tensors[:1])

    def buffers(self) -> Iterator[Tensor]:
        return iter(self._tensors[1:])

    def to(self, device: str) -> "Module":
        _current.log("to", module=self.name, device=device, cloned=all(t.data.cloned for t in self._tensors))
        return self


class Past:
    """The prompt's key and value cache, as faster's loop hands it to ``prefill_kv``."""

    def __init__(self, length: int) -> None:
        self.length = length

    def get_seq_length(self) -> int:
        return self.length


class Codec:
    def __init__(self) -> None:
        self.model, self.device = Module("codec"), "cpu"

    def get_decode_upsample_rate(self) -> int:
        return UPSAMPLE


class SpeechModel(Module):
    def __init__(self) -> None:
        super().__init__("tts")
        self.speech_tokenizer = Codec()
        predictor = SimpleNamespace(model=SimpleNamespace(config="predictor-config"))
        self.talker = SimpleNamespace(code_predictor=predictor, model="talker-backbone")
        self.config = SimpleNamespace(talker_config=SimpleNamespace(hidden_size=2048))


class Wrapper:
    """qwen-tts's ``Qwen3TTSModel``."""

    def __init__(self) -> None:
        self.model, self.device = SpeechModel(), "cpu"
        self.processor = SimpleNamespace(tokenizer=self._tokenize)

    @staticmethod
    def from_pretrained(path: str, **options: Any) -> "Wrapper":
        _current.log("qwen_tts.from_pretrained", path=path, **options)
        return Wrapper()

    def _tokenize(self, text: str) -> dict[str, list[int]]:
        return {"input_ids": list(range(_current.tokens.get(text, len(text.split()))))}

    def create_voice_clone_prompt(self, **arguments: Any) -> list[str]:
        _current.log("create_voice_clone_prompt", **arguments)
        return ["prompt"]

    def generate_voice_design(self, **arguments: Any) -> tuple[list[np.ndarray], int]:
        _current.log("stock.design", **arguments)
        return _current.speech(arguments["text"], arguments["max_new_tokens"])

    def generate_voice_clone(self, **arguments: Any) -> tuple[list[np.ndarray], int]:
        _current.log("stock.clone", **arguments)
        return _current.speech(arguments["text"], arguments["max_new_tokens"])


class PredictorGraph:
    def __init__(self, *arguments: Any, **options: Any) -> None:
        _current.log("PredictorGraph", arguments=arguments, **options)


class TalkerGraph:
    def __init__(self, model: Any, config: Any, **options: Any) -> None:
        _current.log("TalkerGraph", model=model, config=config, **options)
        self.max_seq_len = options["max_seq_len"]

    def capture(self, **options: Any) -> None:
        _current.log("capture", max_seq_len=self.max_seq_len, **options)

    def prefill_kv(self, past: Past) -> int:
        if past.length > self.max_seq_len:
            raise RuntimeError(f"Input is too long: prefill has {past.length} tokens")
        _current.log("prefill_kv", max_seq_len=self.max_seq_len, length=past.length)
        return past.length


class FasterQwen3TTS:
    def __init__(self, base: Any, predictor: Any, talker: Any, **options: Any) -> None:
        _current.log("FasterQwen3TTS", base=base, talker=talker.max_seq_len, **options)
        self.model, self.predictor_graph, self.talker_graph = base, predictor, talker

    def warmup(self) -> None:
        _current.log("warmup")
        self.talker_graph.capture(prefill_len=100, num_warmup=3)

    def generate_voice_design(self, **arguments: Any) -> tuple[list[np.ndarray], int]:
        _current.log("faster.design", **arguments)
        return _current.speech(arguments["text"], arguments["max_new_tokens"], self.talker_graph)

    def generate_voice_clone(self, **arguments: Any) -> tuple[list[np.ndarray], int]:
        _current.log("faster.clone", **arguments)
        return _current.speech(arguments["text"], arguments["max_new_tokens"], self.talker_graph)


class Batch(dict[str, Any]):
    def to(self, *arguments: Any) -> "Batch":
        _current.log("inputs.to", arguments=arguments)
        return self


class Recognizer(Module):
    generation_config = SimpleNamespace(eos_token_id=[EOS], do_sample=False)

    @classmethod
    def from_pretrained(cls, path: str, **options: Any) -> "Recognizer":
        _current.log("asr.from_pretrained", path=path, **options)
        return cls("asr")

    def generate(self, **arguments: Any) -> np.ndarray:
        _current.log("asr.generate", inference=_current.inference, **arguments)
        count = min(_current.asr_tokens, arguments["max_new_tokens"])
        new = np.arange(1, count + 1)
        if _current.asr_ended:
            new[-1] = EOS
        return np.concatenate([arguments["input_ids"], new[None, :]], axis=1)


class Aligner(Module):
    config = SimpleNamespace(timestamp_token_id=TIMESTAMP)

    @classmethod
    def from_pretrained(cls, path: str, **options: Any) -> "Aligner":
        _current.log("align.from_pretrained", path=path, **options)
        return cls("align")

    def __call__(self, **arguments: Any) -> SimpleNamespace:
        _current.log("align.forward", inference=_current.inference, **arguments)
        return SimpleNamespace(logits="logits")


class Processor:
    @staticmethod
    def from_pretrained(path: str, **options: Any) -> "Processor":
        _current.log("processor.from_pretrained", path=path, **options)
        return Processor()

    def apply_transcription_request(self, **arguments: Any) -> Batch:
        _current.log("apply_transcription_request", **arguments)
        return Batch(input_ids=np.zeros((1, 7), dtype=np.int64), input_features="features")

    def decode(self, tokens: Any, **options: Any) -> dict[str, str]:
        _current.log("decode", tokens=[int(token) for token in tokens], **options)
        return {"transcription": "Hello there."}

    def prepare_forced_aligner_inputs(self, **arguments: Any) -> tuple[Batch, list[list[str]]]:
        _current.log("prepare_forced_aligner_inputs", **arguments)
        return Batch(input_ids="aligner-ids"), [["hello"]]

    def decode_forced_alignment(self, **arguments: Any) -> list[list[dict[str, Any]]]:
        _current.log("decode_forced_alignment", **arguments)
        return [_current.words]


@contextmanager
def _inference_mode() -> Iterator[None]:
    _current.inference = True
    try:
        yield
    finally:
        _current.inference = False


def _read(source: object, **options: Any) -> tuple[np.ndarray, int]:
    if hasattr(source, "read"):
        data = source.read()  # type: ignore[union-attr]
        _current.log("soundfile.read", data=data, **options)
    else:
        _current.log("soundfile.read", path=source, **options)
    return np.full(48_000, 0.1, dtype=np.float32), RATE


def _module(name: str, **members: Any) -> ModuleType:
    module = ModuleType(name)
    vars(module).update(members)
    return module


def install(monkeypatch: pytest.MonkeyPatch) -> Libraries:
    """Put the stand-ins in ``sys.modules`` for one test and return the fresh ``Libraries`` they answer from."""
    global _current
    _current = libraries = Libraries()
    cuda = SimpleNamespace(
        is_available=lambda: libraries.cuda,
        get_device_name=lambda index: f"NVIDIA GB10 #{index}",
        synchronize=lambda: libraries.log("synchronize"),
        memory_allocated=lambda: 4_200_000_000,
        OutOfMemoryError=OutOfMemoryError,
    )
    modules = {
        "torch": _module(
            "torch",
            bfloat16=BF16,
            device=lambda name: f"device:{name}",
            cuda=cuda,
            version=SimpleNamespace(cuda="13.2"),
            backends=SimpleNamespace(cudnn=SimpleNamespace(enabled=True)),
            inference_mode=_inference_mode,
            AcceleratorError=AcceleratorError,
        ),
        "qwen_tts": _module("qwen_tts", Qwen3TTSModel=Wrapper),
        "faster_qwen3_tts": _module("faster_qwen3_tts", FasterQwen3TTS=FasterQwen3TTS),
        "faster_qwen3_tts.predictor_graph": _module("faster_qwen3_tts.predictor_graph", PredictorGraph=PredictorGraph),
        "faster_qwen3_tts.talker_graph": _module("faster_qwen3_tts.talker_graph", TalkerGraph=TalkerGraph),
        "transformers": _module(
            "transformers",
            Qwen3ASRForConditionalGeneration=Recognizer,
            AutoModelForTokenClassification=Aligner,
            AutoProcessor=Processor,
        ),
        "soundfile": _module("soundfile", read=_read),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    return libraries
